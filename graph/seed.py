"""Builds the knowledge graph from scratch. Run: python graph/seed.py"""
import sys
from pathlib import Path

from retrieval import embed, query, sync_deploys
from seed_data import INCIDENTS, RUNBOOKS

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config  # noqa: E402

TOPOLOGY = Path(__file__).with_name("topology.yaml")


def main():
    print("Clearing graph...")
    query("MATCH (n) DETACH DELETE n")
    for label, key in [("Service", "name"), ("Incident", "id"), ("Runbook", "id"), ("Deploy", "id")]:
        query(f"CREATE CONSTRAINT {label.lower()}_key IF NOT EXISTS "
              f"FOR (n:{label}) REQUIRE n.{key} IS UNIQUE")

    print("Adding services...")
    services = config.load()["services"]
    for name, info in services.items():
        query("MERGE (s:Service {name: $name}) SET s.type = $type, s.team = $team",
              name=name, type=info["type"], team=info["team"])
    for name, info in services.items():
        for target in info.get("calls", []):
            query("MATCH (a:Service {name: $a}), (b:Service {name: $b}) MERGE (a)-[:CALLS]->(b)",
                  a=name, b=target)

    print("Adding runbooks (first run downloads the embedding model)...")
    for rb in RUNBOOKS:
        text = f'{rb["title"]}. {" ".join(rb["steps"])}'
        query("MERGE (r:Runbook {id: $id}) SET r.title = $title, r.steps = $steps, r.embedding = $vec",
              id=rb["id"], title=rb["title"], steps=rb["steps"], vec=embed(text))

    print("Adding past incidents...")
    for inc in INCIDENTS:
        query("""
            MERGE (i:Incident {id: $id})
            SET i.title = $title, i.summary = $summary, i.cause_type = $cause_type,
                i.date = $date, i.embedding = $vec
            WITH i
            MATCH (r:Runbook {id: $runbook})
            MERGE (i)-[:RESOLVED_BY]->(r)
        """, id=inc["id"], title=inc["title"], summary=inc["summary"], cause_type=inc["cause_type"],
              date=inc["date"], runbook=inc["runbook"], vec=embed(f'{inc["title"]}. {inc["summary"]}'))
        if inc["root_cause"]:
            query("MATCH (i:Incident {id: $id}), (s:Service {name: $svc}) MERGE (i)-[:ROOT_CAUSE]->(s)",
                  id=inc["id"], svc=inc["root_cause"])
        for svc in inc["affected"]:
            query("MATCH (i:Incident {id: $id}), (s:Service {name: $svc}) MERGE (i)-[:AFFECTED]->(s)",
                  id=inc["id"], svc=svc)

    print("Creating vector indexes...")
    for label, index in [("Incident", "incident_embedding"), ("Runbook", "runbook_embedding")]:
        query(f"""
            CREATE VECTOR INDEX {index} IF NOT EXISTS FOR (n:{label}) ON n.embedding
            OPTIONS {{indexConfig: {{`vector.dimensions`: 384, `vector.similarity_function`: 'cosine'}}}}
        """)
    query("CALL db.awaitIndexes(60)")

    print(f"Synced {sync_deploys()} deploys from data/deploys.jsonl")
    for row in query("MATCH (n) RETURN labels(n)[0] AS label, count(*) AS count ORDER BY label"):
        print(f'  {row["label"]:<10} {row["count"]}')
    print("Done. Open http://localhost:7474 to explore the graph.")


if __name__ == "__main__":
    main()