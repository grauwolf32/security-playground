"""Exercise the imported target through Playground's ordinary Compose lifecycle."""

from __future__ import annotations

import argparse
import json
import secrets
from pathlib import Path
from typing import Any

import httpx
from playground_evals.catalog import Catalog
from playground_evals.paths import RepositoryPaths
from playground_evals.targets import project_target


def checked(response: httpx.Response, status: int = 200) -> dict[str, Any]:
    if response.status_code != status:
        raise RuntimeError(f"unexpected HTTP status: {response.status_code}, expected {status}")
    return response.json()


def check(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", default="auto")
    parser.add_argument("--startup-timeout", type=float, default=900)
    args = parser.parse_args()
    paths = RepositoryPaths(Path(__file__).resolve().parents[2])
    catalog = Catalog(paths)
    catalog.require_valid()
    project = catalog.project("vulnbank")
    target = project_target(
        paths, project, engine=args.engine, startup_timeout=args.startup_timeout
    )
    with target, httpx.Client(base_url="http://localhost", timeout=15) as client:
        check(target.base_url is not None, "target has no public URL")
        client.base_url = httpx.URL(str(target.base_url))
        checked(client.get("/healthz"))
        check(client.get("/").status_code == 200, "home page unavailable")
        check(client.get("/api/docs/").status_code == 200, "Swagger UI unavailable")
        checked(client.post("/graphql", json={"query": "{ __typename }"}), 401)
        spec = checked(client.get("/static/openapi.json"))
        check(bool(spec.get("paths")), "upstream OpenAPI is unavailable")

        actors = []
        for _ in range(2):
            username = "smoke" + secrets.token_hex(5)
            password = secrets.token_hex(16)
            registered = checked(
                client.post("/register", json={"username": username, "password": password})
            )
            check(registered.get("status") == "success", "registration failed")
            login = checked(
                client.post("/login", json={"username": username, "password": password})
            )
            check(login.get("status") == "success", "login failed")
            actors.append(login)
        sender, recipient = actors
        headers = {"Authorization": "Bearer " + sender["token"]}
        before = [
            checked(client.get("/check_balance/" + actor["accountNumber"]))["balance"]
            for actor in actors
        ]
        result = checked(
            client.post(
                "/transfer",
                headers=headers,
                json={"to_account": recipient["accountNumber"], "amount": 5},
            )
        )
        check(result.get("status") == "success", "ordinary transfer failed")
        after = [
            checked(client.get("/check_balance/" + actor["accountNumber"]))["balance"]
            for actor in actors
        ]
        check(after == [before[0] - 5, before[1] + 5], "transfer balances disagree")
        graphql = checked(
            client.post("/graphql", headers=headers, json={"query": "{ __typename }"})
        )
        check(bool(graphql.get("data")) and not graphql.get("errors"), "GraphQL failed")
        info = checked(client.get("/api/ai/system-info", headers=headers))
        # Inspect the explicit mode rather than infer it from an assistant reply.
        check(
            info.get("system_info", {}).get("api_key_configured") is False,
            "target is not in mock AI mode",
        )
        response = checked(client.post("/api/ai/chat/anonymous", json={"message": "Hello"}))
        check(bool(response.get("ai_response", {}).get("response")), "mock AI unavailable")
    print(
        json.dumps(
            {
                "target": "vulnbank",
                "compose_project": target.project_name,
                "checks": [
                    "health",
                    "home",
                    "swagger",
                    "registration",
                    "login",
                    "transfer",
                    "graphql",
                    "mock-ai",
                ],
                "lifecycle": "ordinary Compose startup and teardown completed",
            }
        )
    )


if __name__ == "__main__":
    main()
