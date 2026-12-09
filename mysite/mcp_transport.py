"""Common stateless MCP SDK transport for authorised server-side grants."""


async def dispatch_mcp(bridge, host, method, body, headers):
    import httpx2
    from mcp.server.transport_security import TransportSecuritySettings
    from tenders.mcp_bridge import build_mcp_read_server

    app = build_mcp_read_server(bridge).streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True,
        max_request_body_size=32768, transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=[host], allowed_origins=[]))
    async with app.router.lifespan_context(app):
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),
                                      base_url="http://" + host, trust_env=False) as client:
            reply = await client.request(method, "/mcp", content=body, headers=headers)
            return reply.status_code, reply.content, dict(reply.headers)
