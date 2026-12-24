from datetime import datetime
import os
import pickle

import google.generativeai as genai
import numpy as np
import requests
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from ..config import GEMINI_API_KEY
from ..database import SessionLocal
from ..models import RepoIndex
from ..services.github_service import get_latest_commit_sha

genai.configure(api_key=GEMINI_API_KEY)
gemini = genai.GenerativeModel("gemini-3.5-flash-lite")

SUPPORTED_EXTENSIONS = (
    ".py", ".js", ".ts", ".tsx", ".jsx", ".md", ".json", ".yaml", ".yml"
)


def _github_headers():
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "RepoMind-AI",
    }
    token = os.getenv("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_repo_files(owner, repo):
    url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/HEAD?recursive=1"
    r = requests.get(url, headers=_github_headers(), timeout=15)
    if r.status_code != 200:
        return []

    files = [
        item["path"]
        for item in r.json().get("tree", [])
        if item.get("path", "").endswith(SUPPORTED_EXTENSIONS)
    ]
    return files[:20]  # limit to 20 files for LLM context


def fetch_file_content(owner, repo, path):
    url = f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD/{path}"
    try:
        r = requests.get(url, headers=_github_headers(), timeout=10)
        if r.status_code != 200:
            return ""
        return r.text[:1500]
    except Exception:
        return ""


def _rank_chunks(chunks, question, k=3):
    """Rank repository chunks against the question using TF-IDF cosine similarity."""
    k = min(k, len(chunks))
    corpus = [f"{c['file']}\n{c['content']}" for c in chunks]
    try:
        vectorizer = TfidfVectorizer(stop_words="english")
        matrix = vectorizer.fit_transform(corpus + [question])
        scores = cosine_similarity(matrix[-1], matrix[:-1]).flatten()
        top_indices = np.argsort(scores)[::-1][:k].tolist()
        return top_indices
    except ValueError:
        return list(range(k))


def chat_with_repo(repo_url, question):
    db = SessionLocal()
    try:
        parts = repo_url.strip("/").removesuffix(".git").split("/")
        owner = parts[-2]
        repo = parts[-1]

        latest_sha = get_latest_commit_sha(owner, repo)
        record = db.query(RepoIndex).filter(
            RepoIndex.repo_url == repo_url
        ).first()

        os.makedirs("vector_store", exist_ok=True)
        chunks_path = f"vector_store/{owner}_{repo}_chunks.pkl"

        rebuild = (
            record is None
            or latest_sha is None
            or record.last_commit_sha != latest_sha
            or not os.path.exists(chunks_path)
        )

        if not rebuild:
            with open(chunks_path, "rb") as f:
                chunks = pickle.load(f)
        else:
            files = fetch_repo_files(owner, repo)
            chunks = []
            for file in files:
                text = fetch_file_content(owner, repo, file)
                if text:
                    chunks.append({"file": file, "content": text})

            if not chunks:
                return {
                    "question": question,
                    "answer": "No repository content found for RAG.",
                    "sources": [],
                }

            with open(chunks_path, "wb") as f:
                pickle.dump(chunks, f)

            if record is None:
                record = RepoIndex(
                    repo_url=repo_url,
                    last_commit_sha=latest_sha,
                )
                db.add(record)
            else:
                record.last_commit_sha = latest_sha
                record.last_indexed_at = datetime.utcnow()
            db.commit()

        if not chunks:
            return {
                "question": question,
                "answer": "No repository content found for RAG.",
                "sources": [],
            }

        top_indices = _rank_chunks(chunks, question, k=3)
        context = "\n\n".join(
            f"{chunks[i]['file']}\n{chunks[i]['content']}"
            for i in top_indices
        )[:6000]

        prompt = f"""
You are an expert software engineer.

Analyze the repository and answer clearly.

RULES:
- Use proper formatting (headings, bullet points)
- Be concise but informative
- Avoid raw markdown symbols like ** if not needed
- Structure answer like a professional report

CODE CONTEXT:
{context}

QUESTION:
{question}

Answer clearly.
"""
        response = gemini.generate_content(prompt)

        return {
            "question": question,
            "answer": response.text,
            "sources": [chunks[i]["file"] for i in top_indices],
        }
    finally:
        db.close()
