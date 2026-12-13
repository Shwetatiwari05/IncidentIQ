"""Graph RAG retrieval over the IncidentIQ knowledge graph (Neo4j)."""
import json
import os
from functools import lru_cache
from pathlib import Path

from neo4j import GraphDatabase

ROOT = Path(__file__).resolve().parent.parent
DEPLOYS_FILE = ROOT / "data" / "deploys.jsonl"

NEO4J_URI = os.getenv("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER = os.getenv("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD", "incidentiq123")
EMBED_MODEL = "BAAI/bge-small-en-v1.5"  # small, runs on CPU, 384-dimensional vectors


@lru_cache
def get_driver():
    return GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASSWORD))


@lru_cache
def get_model():
    from sentence_transformers import SentenceTransformer  # slow import, so load only once
    return SentenceTransformer(EMBED_MODEL)


def embed(text: str) -> list[float]:
    return get_model().encode(text, normalize_embeddings=True).tolist()


def query(cypher: str, **params) -> list[dict]:
    records, _, _ = get_driver().execute_query(cypher, params)
    return [record.data() for record in records]


def sync_deploys() -> int:
    """Copy deploys recorded by the chaos script (data/deploys.jsonl) into the graph."""
    if not DEPLOYS_FILE.exists():
        return 0
    rows = [json.loads(line) for line in DEPLOYS_FILE.read_text().splitlines() if line.strip()]
    for row in rows:
        row["id"] = f'{row["service"]}-{row["version"]}-{row["ts"]}'
    query("""
        UNWIND $rows AS r
        MATCH (s:Service {name: r.service})
        MERGE (d:Deploy {id: r.id})
        SET d.service = r.service, d.version = r.version, d.ts = r.ts, d.change = r.change
        MERGE (d)-[:DEPLOYED_TO]->(s)
    """, rows=rows)
    return len(rows)


def get_service_topology(service: str) -> dict:
    """What this service depends on (downstream) and what depends on it (upstream)."""
    paths = query("""
        MATCH p = (s:Service {name: $service})-[:CALLS*1..3]->(t:Service)
        RETURN [n IN nodes(p) | n.name] AS path
    """, service=service)
    dependents = query("""
        MATCH (u:Service)-[:CALLS*1..3]->(s:Service {name: $service})
        RETURN DISTINCT u.name AS name
    """, service=service)
    return {
        "service": service,
        "dependency_paths": [" -> ".join(p["path"]) for p in paths],
        "dependents": [d["name"] for d in dependents],
    }


def get_recent_deploys(service: str, minutes: int = 60) -> list[dict]:
    """Deploys in the last N minutes on this service or anything it depends on."""
    sync_deploys()
    return query("""
        MATCH (s:Service {name: $service})-[:CALLS*0..3]->(t:Service)<-[:DEPLOYED_TO]-(d:Deploy)
        WHERE datetime(d.ts) > datetime() - duration({minutes: $minutes})
        RETURN DISTINCT t.name AS service, d.version AS version, d.change AS change, d.ts AS ts
        ORDER BY ts DESC
    """, service=service, minutes=minutes)


def find_similar_incidents(text: str, k: int = 3) -> list[dict]:
    """Vector search over past incidents, plus their root cause and runbook from the graph."""
    return query("""
        CALL db.index.vector.queryNodes('incident_embedding', $k, $vec) YIELD node, score
        OPTIONAL MATCH (node)-[:ROOT_CAUSE]->(rc:Service)
        OPTIONAL MATCH (node)-[:RESOLVED_BY]->(rb:Runbook)
        RETURN node.id AS id, node.title AS title, node.summary AS summary,
               rc.name AS root_cause_service, node.cause_type AS cause_type,
               rb.title AS runbook, round(score, 3) AS score
        ORDER BY score DESC
    """, k=k, vec=embed(text))


def search_runbooks(text: str, k: int = 2) -> list[dict]:
    return query("""
        CALL db.index.vector.queryNodes('runbook_embedding', $k, $vec) YIELD node, score
        RETURN node.id AS id, node.title AS title, node.steps AS steps, round(score, 3) AS score
        ORDER BY score DESC
    """, k=k, vec=embed(text))


def graph_context(service: str, alert_text: str, minutes: int = 60) -> dict:
    """Graph RAG: everything the agent should know before it starts investigating."""
    return {
        "topology": get_service_topology(service),
        "recent_deploys": get_recent_deploys(service, minutes),
        "similar_incidents": find_similar_incidents(alert_text),
    }


if __name__ == "__main__":
    from pprint import pprint
    pprint(graph_context("gateway", "gateway p95 latency above 1 second"), width=110)