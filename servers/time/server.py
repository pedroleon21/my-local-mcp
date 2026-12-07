import os
import json
import logging
import uvicorn
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from mcp.server.sse import SseServerTransport
from mcp.server import Server
from mcp.types import Tool, TextContent
from mcp_server_time.server import TimeServer, TimeTools, get_local_tz

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("mcp-time")

PUBLIC_PREFIX = os.environ.get("MCP_PUBLIC_PREFIX", "").rstrip("/")
local_tz = str(get_local_tz(os.environ.get("LOCAL_TIMEZONE")))
time_server = TimeServer()
app_mcp = Server("mcp-time")

# --- Ferramentas MCP ---
TOOLS_DEFINITIONS = [
    {
        "name": TimeTools.GET_CURRENT_TIME.value,
        "description": "Get current time in a specific timezone",
        "inputSchema": {
            "type": "object",
            "properties": {
                "timezone": {
                    "type": "string",
                    "description": f"IANA timezone name (e.g., 'America/New_York', 'Europe/London'). Use '{local_tz}' as local timezone if no timezone provided by the user.",
                }
            },
            "required": ["timezone"],
        },
    },
    {
        "name": TimeTools.CONVERT_TIME.value,
        "description": "Convert time between timezones",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_timezone": {
                    "type": "string",
                    "description": f"Source IANA timezone name (e.g., 'America/New_York', 'Europe/London'). Use '{local_tz}' as local timezone if no source timezone provided by the user.",
                },
                "time": {
                    "type": "string",
                    "description": "Time to convert in 24-hour format (HH:MM)",
                },
                "target_timezone": {
                    "type": "string",
                    "description": f"Target IANA timezone name (e.g., 'Asia/Tokyo', 'America/San_Francisco'). Use '{local_tz}' as local timezone if no target timezone provided by the user.",
                },
            },
            "required": ["source_timezone", "time", "target_timezone"],
        },
    },
]

# Configura SDK MCP nativo para SSE
@app_mcp.list_tools()
async def list_tools() -> list[Tool]:
    return [Tool(**t) for t in TOOLS_DEFINITIONS]

@app_mcp.call_tool()
async def call_tool(name: str, arguments: dict):
    if name == TimeTools.GET_CURRENT_TIME.value:
        tz = arguments.get("timezone", local_tz)
        res = time_server.get_current_time(tz)
        return [TextContent(type="text", text=json.dumps(res.model_dump(), indent=2))]
    elif name == TimeTools.CONVERT_TIME.value:
        res = time_server.convert_time(
            arguments["source_timezone"],
            arguments["time"],
            arguments["target_timezone"]
        )
        return [TextContent(type="text", text=json.dumps(res.model_dump(), indent=2))]
    raise ValueError(f"Unknown tool: {name}")

sse = SseServerTransport(f"{PUBLIC_PREFIX}/messages/")

async def handle_sse(request: Request):
    async with sse.connect_sse(
        request.scope, request.receive, request._send
    ) as (read_stream, write_stream):
        await app_mcp.run(
            read_stream,
            write_stream,
            app_mcp.create_initialization_options()
        )

async def handle_messages(request: Request):
    await sse.handle_post_message(request.scope, request.receive, request._send)

# --- Handler MCP over HTTP / JSON-RPC (POST /, POST /mcp) ---
async def handle_jsonrpc(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "error": {"code": -32700, "message": "Parse error"}, "id": None}, status_code=400)

    req_id = body.get("id")
    method = body.get("method")
    params = body.get("params", {})

    logger.info(f"JSON-RPC method: {method}, id: {req_id}")

    if method == "initialize":
        return JSONResponse({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                "capabilities": {
                    "tools": {"listChanged": False}
                },
                "serverInfo": {
                    "name": "mcp-time",
                    "version": "1.0.0"
                }
            }
        })
    elif method == "notifications/initialized":
        return Response(status_code=204)
    elif method == "ping":
        return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {}})
    elif method == "tools/list":
        return JSONResponse({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": TOOLS_DEFINITIONS
            }
        })
    elif method == "tools/call":
        tool_name = params.get("name")
        args = params.get("arguments", {})
        try:
            if tool_name == TimeTools.GET_CURRENT_TIME.value:
                tz = args.get("timezone", local_tz)
                res = time_server.get_current_time(tz)
                output = json.dumps(res.model_dump(), indent=2)
            elif tool_name == TimeTools.CONVERT_TIME.value:
                res = time_server.convert_time(
                    args["source_timezone"],
                    args["time"],
                    args["target_timezone"]
                )
                output = json.dumps(res.model_dump(), indent=2)
            else:
                return JSONResponse({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {tool_name}"}
                }, status_code=400)

            return JSONResponse({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": output}],
                    "isError": False
                }
            })
        except Exception as err:
            return JSONResponse({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": str(err)}],
                    "isError": True
                }
            })
    else:
        return JSONResponse({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"}
        }, status_code=400)

# --- Handler Root (GET ou POST) ---
async def root_handler(request: Request):
    if request.method == "POST":
        return await handle_jsonrpc(request)
    
    # Se for GET solicitando SSE
    accept = request.headers.get("accept", "")
    if "text/event-stream" in accept:
        return await handle_sse(request)

    # Retorno informativo em GET padrão
    prefix = PUBLIC_PREFIX or ""
    return JSONResponse({
        "name": "mcp-time",
        "status": "ok",
        "endpoints": {
            "http_mcp": f"{prefix}/",
            "streamable_http": f"{prefix}/mcp",
            "sse": f"{prefix}/sse",
            "messages": f"{prefix}/messages/",
            "health": f"{prefix}/healthz"
        },
        "tools": [t["name"] for t in TOOLS_DEFINITIONS]
    })

async def healthz(request: Request):
    return JSONResponse({"status": "ok", "service": "mcp-time"})

middleware = [
    Middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["*"]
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
    ]
)

if __name__ == "__main__":
    port = int(os.environ.get("MCP_HTTP_PORT", "8000"))
    uvicorn.run(starlette_app, host="0.0.0.0", port=port)
