import os
import re
import gzip
import json
import math
import time
import sqlite3
from collections import Counter
from dotenv import load_dotenv
from langchain_groq import ChatGroq
from langchain_core.prompts import PromptTemplate

load_dotenv()

CHUNKS_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "chunks.json.gz")

REFUSAL_MESSAGE = (
    "I can only provide objective facts based on official mutual fund documents. "
    "I cannot provide investment advice, recommendations, or speculative opinions. "
    "For more information, please visit the [AMFI Investor Education portal](https://www.amfiindia.com/investor-corner)."
)


def is_advisory_query(query: str) -> bool:
    """Heuristic classifier for advisory/opinionated queries."""
    advisory_keywords = [
        "should i", "recommend", "better", "best", "versus", "vs",
        "advice", "buy or sell", "predict", "future", "opinion", "worth"
    ]
    query_lower = query.lower()
    return any(kw in query_lower for kw in advisory_keywords)


def format_date(iso_str):
    if not iso_str:
        return "Unknown date"
    return iso_str.split("T")[0]


def log_telemetry(query, latency, chunks_retrieved, final_answer):
    """Observability logger; uses /tmp on Vercel's read-only filesystem."""
    try:
        if os.environ.get("VERCEL"):
            db_path = "/tmp/telemetry.db"
        else:
            db_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "telemetry.db")
        conn = sqlite3.connect(db_path)
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS logs
                     (timestamp DATETIME DEFAULT CURRENT_TIMESTAMP, query TEXT, latency REAL, chunks INTEGER, answer TEXT)''')
        c.execute("INSERT INTO logs (query, latency, chunks, answer) VALUES (?, ?, ?, ?)",
                  (query, latency, chunks_retrieved, final_answer))
        conn.commit()
        conn.close()
    except Exception:
        pass


def _tokenize(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


class BM25Retriever:
    """Lightweight pure-Python BM25 retriever over exported chunks."""

    def __init__(self, chunks: list[dict], k1: float = 1.5, b: float = 0.75):
        self.chunks = chunks
        self.k1 = k1
        self.b = b
        self.doc_tokens = [_tokenize(c["text"]) for c in chunks]
        self.doc_freqs = [Counter(tokens) for tokens in self.doc_tokens]
        self.doc_lens = [len(tokens) for tokens in self.doc_tokens]
        self.avg_dl = sum(self.doc_lens) / len(self.doc_lens) if self.doc_lens else 1.0

        df = Counter()
        for freqs in self.doc_freqs:
            for term in freqs:
                df[term] += 1
        n_docs = len(self.chunks)
        self.idf = {
            term: math.log((n_docs - freq + 0.5) / (freq + 0.5) + 1.0)
            for term, freq in df.items()
        }

    def search(self, query: str, top_k: int = 3) -> list[dict]:
        q_tokens = _tokenize(query)
        scores = []
        for idx, freqs in enumerate(self.doc_freqs):
            dl = self.doc_lens[idx]
            score = 0.0
            for term in q_tokens:
                if term not in freqs:
                    continue
                tf = freqs[term]
                idf = self.idf.get(term, 0.0)
                denom = tf + self.k1 * (1.0 - self.b + self.b * (dl / self.avg_dl))
                score += idf * (tf * (self.k1 + 1.0)) / denom
            if score > 0:
                scores.append((score, idx))
        scores.sort(key=lambda x: x[0], reverse=True)
        return [self.chunks[idx] for _, idx in scores[:top_k]]


class RAGPipeline:
    def __init__(self):
        with gzip.open(CHUNKS_PATH, "rt", encoding="utf-8") as f:
            chunks = json.load(f)
        self.retriever = BM25Retriever(chunks)
        self.llm = ChatGroq(model_name="openai/gpt-oss-20b", temperature=0.0)

        self.rewrite_prompt = PromptTemplate(
            input_variables=["query"],
            template="Rewrite this query to be clear and optimized for semantic search of mutual funds. Output ONLY the rewritten query.\nQuery: {query}\nRewritten:"
        )

        self.prompt = PromptTemplate(
            input_variables=["context", "question"],
            template="""You are an AI assistant designed to answer questions about mutual funds based ONLY on the provided context. 
Keep your answers under 3 sentences. Do NOT provide financial advice. 
Note: If the user asks for the 'price' or 'current price', you MUST look for the 'NAV' (Net Asset Value) in the context and provide that value as the answer.
If the context does not contain the answer, say 'I do not have this information.'

Context:
{context}

Question:
{question}

Answer:"""
        )

    def process_query(self, query: str) -> str:
        start_time = time.time()

        if is_advisory_query(query):
            latency = time.time() - start_time
            log_telemetry(query, latency, 0, REFUSAL_MESSAGE)
            return REFUSAL_MESSAGE

        rewrite_chain = self.rewrite_prompt | self.llm
        rewritten_query = rewrite_chain.invoke({"query": query}).content.strip()

        top_docs = self.retriever.search(rewritten_query, top_k=3)
        if not top_docs:
            return "I do not have this information in my knowledge base."

        context = "\n\n".join([d["text"] for d in top_docs])
        chain = self.prompt | self.llm
        result = chain.invoke({"context": context, "question": query})
        raw_answer = result.content.strip()

        sentences = re.split(r'(?<=[.!?]) +', raw_answer)
        if len(sentences) > 3:
            raw_answer = " ".join(sentences[:3])

        best_doc = top_docs[0]
        metadata = best_doc.get("metadata", {})
        source_url = metadata.get("source_url", "Unknown source")
        fund_name = metadata.get("fund_name", "Unknown Fund")

        footer = f"\n\nSource: [{fund_name}]({source_url})\n> Last updated from sources: 2026-07-03"
        final_answer = raw_answer + footer

        latency = time.time() - start_time
        log_telemetry(query, latency, len(top_docs), final_answer)

        return final_answer
