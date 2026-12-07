import json
import logging
import os
from typing import Any

import httpx
import uvicorn
from mcp.server import Server
from mcp.server.sse import SseServerTransport
from mcp.types import TextContent, Tool
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("mcp-redmine")

PUBLIC_PREFIX = os.environ.get("MCP_PUBLIC_PREFIX", "").rstrip("/")
REDMINE_URL = os.environ.get("REDMINE_URL", "").strip().rstrip("/")
REDMINE_API_KEY = os.environ.get("REDMINE_API_KEY", "").strip()
REDMINE_TIMEOUT = float(os.environ.get("REDMINE_TIMEOUT", "30"))
REDMINE_VERIFY_SSL = os.environ.get("REDMINE_VERIFY_SSL", "true").strip().lower() not in {
    "0",
    "false",
    "no",
}

app_mcp = Server("mcp-redmine")

TOOLS_DEFINITIONS = [
    {
        "name": "list_issues",
        "description": (
            "List/filter Redmine issues (demandas) in read-only mode. "
            "Supports filtering by project, status, assignee, tracker, priority, subject, dates, and pagination."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "Project identifier (slug) or numeric ID.",
                },
                "status_id": {
                    "type": "string",
                    "description": "Filter by status: 'open' (default), 'closed', '*', or numeric status ID.",
                    "default": "open",
                },
                "assigned_to_id": {
                    "type": "string",
                    "description": "Assignee user ID or 'me' for the API key owner.",
                },
                "author_id": {
                    "type": "string",
                    "description": "Author user ID or 'me'.",
                },
                "tracker_id": {
                    "type": "integer",
                    "description": "Tracker numeric ID.",
                },
                "priority_id": {
                    "type": "integer",
                    "description": "Priority numeric ID.",
                },
                "query_id": {
                    "type": "integer",
                    "description": "Saved Redmine query ID.",
                },
                "subject": {
                    "type": "string",
                    "description": "Filter by subject substring (prefix '~' is added automatically if omitted).",
                },
                "created_on": {
                    "type": "string",
                    "description": "Redmine date filter (e.g. '>=2026-01-01' or '><2026-01-01|2026-01-31').",
                },
                "updated_on": {
                    "type": "string",
                    "description": "Redmine date filter (e.g. '>=2026-12-01').",
                },
                "sort": {
                    "type": "string",
                    "description": "Sort field and direction (default: 'updated_on:desc').",
                    "default": "updated_on:desc",
                },
                "limit": {
                    "type": "integer",
                    "description": "Number of results per page (1-100, default: 25).",
                    "default": 25,
                    "minimum": 1,
                    "maximum": 100,
                },
                "offset": {
                    "type": "integer",
                    "description": "Pagination offset (default: 0).",
                    "default": 0,
                    "minimum": 0,
                },
            },
        },
    },
    {
        "name": "get_issue",
        "description": (
            "Read full details of a single Redmine issue (demanda) by ID, including description, "
            "comment/change history (journals), subtasks, relations, attachments, and custom fields."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "issue_id": {
                    "type": "integer",
                    "description": "Numeric Redmine issue ID.",
                    "minimum": 1,
                },
                "include_journals": {
                    "type": "boolean",
                    "description": "Include comments and change history (default: true).",
                    "default": True,
                },
                "include_attachments": {
                    "type": "boolean",
                    "description": "Include attachment metadata (default: true).",
                    "default": True,
                },
                "include_relations": {
                    "type": "boolean",
                    "description": "Include related issues and subtasks (default: true).",
                    "default": True,
                },
            },
            "required": ["issue_id"],
        },
    },
    {
        "name": "search_redmine",
        "description": "Full-text search across Redmine issues, projects, and wiki pages (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search text.",
                },
                "open_issues": {
                    "type": "boolean",
                    "description": "Restrict results to open issues only (default: false).",
                    "default": False,
                },
                "titles_only": {
                    "type": "boolean",
                    "description": "Match only titles/subjects (default: false).",
                    "default": False,
                },
                "issues": {
                    "type": "boolean",
                    "description": "Include issues in search (default: true).",
                    "default": True,
                },
                "wiki_pages": {
                    "type": "boolean",
                    "description": "Include wiki pages in search (default: false).",
                    "default": False,
                },
                "limit": {
                    "type": "integer",
                    "description": "Number of results (1-100, default: 25).",
                    "default": 25,
                    "minimum": 1,
                    "maximum": 100,
                },
                "offset": {
                    "type": "integer",
                    "description": "Pagination offset (default: 0).",
                    "default": 0,
                    "minimum": 0,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "list_projects",
        "description": "List accessible Redmine projects (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Number of projects to return (1-100, default: 50).",
                    "default": 50,
                    "minimum": 1,
                    "maximum": 100,
                },
                "offset": {
                    "type": "integer",
                    "description": "Pagination offset (default: 0).",
                    "default": 0,
                    "minimum": 0,
                },
            },
        },
    },
    {
        "name": "get_project",
        "description": "Read details of a Redmine project including trackers and issue categories.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "Project identifier (slug) or numeric ID.",
                },
            },
            "required": ["project_id"],
        },
    },
    {
        "name": "list_project_members",
        "description": "List members and roles of a Redmine project (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "Project identifier (slug) or numeric ID.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Number of members to return (1-100, default: 50).",
                    "default": 50,
                    "minimum": 1,
                    "maximum": 100,
                },
                "offset": {
                    "type": "integer",
                    "description": "Pagination offset (default: 0).",
                    "default": 0,
                    "minimum": 0,
                },
            },
            "required": ["project_id"],
        },
    },
    {
        "name": "list_time_entries",
        "description": "Read logged time entries in Redmine (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "Optional project ID or slug."},
                "issue_id": {"type": "integer", "description": "Optional issue ID."},
                "user_id": {"type": "string", "description": "Optional user ID or 'me'."},
                "from_date": {"type": "string", "description": "Start date (YYYY-MM-DD)."},
                "to_date": {"type": "string", "description": "End date (YYYY-MM-DD)."},
                "limit": {"type": "integer", "default": 25, "minimum": 1, "maximum": 100},
                "offset": {"type": "integer", "default": 0, "minimum": 0},
            },
        },
    },
    {
        "name": "get_metadata",
        "description": (
            "Read Redmine reference metadata: issue statuses, trackers, priorities, "
            "and current authenticated user info."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]


def is_configured() -> bool:
    """Return True when REDMINE_URL and REDMINE_API_KEY are populated (not placeholders)."""
    if not REDMINE_URL or not REDMINE_API_KEY:
        return False
    if "seu-redmine" in REDMINE_URL or "sua-chave" in REDMINE_API_KEY:
        return False
    return REDMINE_URL.startswith(("http://", "https://"))


def ensure_configured() -> None:
    """Validate that Redmine connection settings are present in .env."""
    if not is_configured():
        raise ValueError(
            "Redmine não configurado. Defina REDMINE_URL e REDMINE_API_KEY no arquivo .env e reinicie o serviço mcp-redmine."
        )


async def redmine_get(path: str, params: dict[str, Any] | None = None) -> dict:
    """Perform a strictly read-only GET request against the Redmine REST API."""
    ensure_configured()
    clean_params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
    url = f"{REDMINE_URL}/{path.lstrip('/')}"
    headers = {
        "X-Redmine-API-Key": REDMINE_API_KEY,
        "Accept": "application/json",
    }

    async with httpx.AsyncClient(
        timeout=REDMINE_TIMEOUT,
        verify=REDMINE_VERIFY_SSL,
        follow_redirects=True,
    ) as client:
        resp = await client.get(url, params=clean_params, headers=headers)
        if resp.status_code == 401:
            raise ValueError("Redmine authentication failed (401): verifique REDMINE_API_KEY no .env.")
        if resp.status_code == 403:
            raise ValueError("Redmine permission denied (403): o usuário não tem permissão de leitura para este recurso.")
        if resp.status_code == 404:
            raise ValueError(f"Recurso não encontrado no Redmine (404): {path}")
        resp.raise_for_status()
        return resp.json()


async def execute_tool(name: str, arguments: dict) -> str:
    """Execute a read-only Redmine MCP tool and return formatted JSON text."""
    args = arguments or {}

    if name == "list_issues":
        subject = args.get("subject")
        if subject and not str(subject).startswith("~"):
            subject = f"~{subject}"
        params = {
            "project_id": args.get("project_id"),
            "status_id": args.get("status_id", "open"),
            "assigned_to_id": args.get("assigned_to_id"),
            "author_id": args.get("author_id"),
            "tracker_id": args.get("tracker_id"),
            "priority_id": args.get("priority_id"),
            "query_id": args.get("query_id"),
            "subject": subject,
            "created_on": args.get("created_on"),
            "updated_on": args.get("updated_on"),
            "sort": args.get("sort", "updated_on:desc"),
            "limit": max(1, min(100, int(args.get("limit", 25)))),
            "offset": max(0, int(args.get("offset", 0))),
        }
        data = await redmine_get("/issues.json", params)
        return json.dumps(data, indent=2, ensure_ascii=False)

    if name == "get_issue":
        issue_id = int(args["issue_id"])
        includes = []
        if args.get("include_journals", True):
            includes.append("journals")
        if args.get("include_attachments", True):
            includes.append("attachments")
        if args.get("include_relations", True):
            includes.extend(["relations", "children"])
        params = {"include": ",".join(includes)} if includes else None
        data = await redmine_get(f"/issues/{issue_id}.json", params)
        return json.dumps(data, indent=2, ensure_ascii=False)

    if name == "search_redmine":
        query = str(args.get("query", "")).strip()
        if not query:
            raise ValueError("Missing required argument: query")
        params = {
            "q": query,
            "open_issues": 1 if args.get("open_issues") else None,
            "titles_only": 1 if args.get("titles_only") else None,
            "issues": 1 if args.get("issues", True) else 0,
            "wiki_pages": 1 if args.get("wiki_pages", False) else 0,
            "limit": max(1, min(100, int(args.get("limit", 25)))),
            "offset": max(0, int(args.get("offset", 0))),
        }
        data = await redmine_get("/search.json", params)
        return json.dumps(data, indent=2, ensure_ascii=False)

    if name == "list_projects":
        params = {
            "limit": max(1, min(100, int(args.get("limit", 50)))),
            "offset": max(0, int(args.get("offset", 0))),
        }
        data = await redmine_get("/projects.json", params)
        return json.dumps(data, indent=2, ensure_ascii=False)

    if name == "get_project":
        project_id = str(args.get("project_id", "")).strip()
        if not project_id:
            raise ValueError("Missing required argument: project_id")
        data = await redmine_get(
            f"/projects/{project_id}.json",
            {"include": "trackers,issue_categories,enabled_modules"},
        )
        return json.dumps(data, indent=2, ensure_ascii=False)

    if name == "list_project_members":
        project_id = str(args.get("project_id", "")).strip()
        if not project_id:
            raise ValueError("Missing required argument: project_id")
        params = {
            "limit": max(1, min(100, int(args.get("limit", 50)))),
            "offset": max(0, int(args.get("offset", 0))),
        }
        data = await redmine_get(f"/projects/{project_id}/memberships.json", params)
        return json.dumps(data, indent=2, ensure_ascii=False)

    if name == "list_time_entries":
        params = {
            "project_id": args.get("project_id"),
            "issue_id": args.get("issue_id"),
            "user_id": args.get("user_id"),
            "from": args.get("from_date"),
            "to": args.get("to_date"),
            "limit": max(1, min(100, int(args.get("limit", 25)))),
            "offset": max(0, int(args.get("offset", 0))),
        }
        data = await redmine_get("/time_entries.json", params)
        return json.dumps(data, indent=2, ensure_ascii=False)

    if name == "get_metadata":
        statuses = await redmine_get("/issue_statuses.json")
        trackers = await redmine_get("/trackers.json")
        priorities = await redmine_get("/enumerations/issue_priorities.json")
        current_user = await redmine_get("/users/current.json")
        return json.dumps(
            {
                "current_user": current_user.get("user"),
                "issue_statuses": statuses.get("issue_statuses", []),
                "trackers": trackers.get("trackers", []),
                "issue_priorities": priorities.get("issue_priorities", []),
            },
            indent=2,
            ensure_ascii=False,
        )

    raise ValueError(f"Unknown tool: {name}")


@app_mcp.list_tools()
async def list_tools() -> list[Tool]:
    return [Tool(**t) for t in TOOLS_DEFINITIONS]


@app_mcp.call_tool()
async def call_tool(name: str, arguments: dict):
    output = await execute_tool(name, arguments or {})
    return [TextContent(type="text", text=output)]


sse = SseServerTransport(f"{PUBLIC_PREFIX}/messages/")


async def handle_sse(request: Request):
    async with sse.connect_sse(
        request.scope, request.receive, request._send
    ) as (read_stream, write_stream):
        await app_mcp.run(
            read_stream,
            write_stream,
            app_mcp.create_initialization_options(),
        )


async def handle_messages(request: Request):
    await sse.handle_post_message(request.scope, request.receive, request._send)


async def handle_jsonrpc(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "error": {"code": -32700, "message": "Parse error"},
                "id": None,
            },
            status_code=400,
        )

    req_id = body.get("id")
    method = body.get("method")
    params = body.get("params") or {}

    logger.info("JSON-RPC method: %s, id: %s", method, req_id)

    if method == "initialize":
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "mcp-redmine", "version": "1.0.0"},
                },
            }
        )
    if method == "notifications/initialized":
        return Response(status_code=204)
    if method == "ping":
        return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {}})
    if method == "tools/list":
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": TOOLS_DEFINITIONS},
            }
        )
    if method == "tools/call":
        tool_name = params.get("name")
        args = params.get("arguments") or {}
        try:
            output = await execute_tool(tool_name, args)
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": output}],
                        "isError": False,
                    },
                }
            )
        except ValueError as err:
            if str(err).startswith("Unknown tool:"):
                return JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": str(err)},
                    },
                    status_code=400,
                )
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": str(err)}],
                        "isError": True,
                    },
                }
            )
        except Exception as err:
            logger.exception("Error calling tool %s", tool_name)
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": str(err)}],
                        "isError": True,
                    },
                }
            )

    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        },
        status_code=400,
    )


async def root_handler(request: Request):
    if request.method == "POST":
        return await handle_jsonrpc(request)

    accept = request.headers.get("accept", "")
    if "text/event-stream" in accept:
        return await handle_sse(request)

    prefix = PUBLIC_PREFIX or ""
    return JSONResponse(
        {
            "name": "mcp-redmine",
            "mode": "read-only",
            "status": "ok",
            "configured": is_configured(),
            "endpoints": {
                "http_mcp": f"{prefix}/",
                "streamable_http": f"{prefix}/mcp",
                "sse": f"{prefix}/sse",
                "messages": f"{prefix}/messages/",
                "health": f"{prefix}/healthz",
            },
            "tools": [t["name"] for t in TOOLS_DEFINITIONS],
        }
    )


async def healthz(request: Request):
    return JSONResponse(
        {
            "status": "ok",
            "service": "mcp-redmine",
            "mode": "read-only",
            "configured": is_configured(),
        }
    )


middleware = [
    Middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["*"],
    )
]

starlette_app = Starlette(
    middleware=middleware,
    routes=[
        Route("/", endpoint=root_handler, methods=["GET", "POST", "OPTIONS"]),
        Route("/mcp", endpoint=root_handler, methods=["GET", "POST", "OPTIONS"]),
        Route("/healthz", endpoint=healthz, methods=["GET"]),
        Route("/sse", endpoint=handle_sse, methods=["GET"]),
        Route("/messages/", endpoint=handle_messages, methods=["POST", "OPTIONS"]),
    ],
)

if __name__ == "__main__":
    port = int(os.environ.get("MCP_HTTP_PORT", "8000"))
    uvicorn.run(starlette_app, host="0.0.0.0", port=port)
