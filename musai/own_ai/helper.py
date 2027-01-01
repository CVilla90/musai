"""`musai-mcp.exe`: the small program Claude starts to talk to MUS+AI (MCP over its input and output).

It knows the list of tools and passes each question to the open app. It has no data, no password and no connection to the
internet. With MUS+AI closed it says so, and works again by itself once it opens.
"""

import json
import os
import sys

from musai.own_ai import catalog, channel

CLOSED = ("MUS+AI isn't open on this computer, or its connection for your own AI is off. Ask the professor to open MUS+AI (and, if it is open, to look "
          "at Settings, This computer), and then try again.")


def _saved() -> dict:
    import keyring

    # The trial of a new installer uses its own names, so it never finds a professor's.
    return json.loads(keyring.get_password(os.environ.get("MUSAI_KEYS", channel.SERVICE), channel.ENTRY) or "{}")


def call(name: str, arguments: dict) -> tuple[bool, str]:
    """`(whether it worked, the text for the AI)`. Never raises."""
    try:
        saved = _saved()
        answer = channel.ask(int(saved["port"]), saved["key"], {"tool": name, "arguments": arguments})
        return bool(answer["ok"]), answer["text"]
    except (KeyError, channel.Closed, channel.Stranger):
        return False, CLOSED
    except Exception as error:
        return False, f"MUS+AI could not answer ({type(error).__name__}). Try again."


def server():
    import anyio
    import mcp_types as types
    from mcp.server.lowlevel import Server

    from musai.version import VERSION

    tools = [types.Tool(name=tool.name, title=tool.title, description=tool.about, input_schema=tool.schema(),
                        annotations=types.ToolAnnotations(title=tool.title, read_only_hint=True, destructive_hint=False, open_world_hint=False))
             for tool in catalog.TOOLS]

    async def list_tools(_context, _params):
        return types.ListToolsResult(tools=tools)

    async def call_tool(_context, params):
        ok, text = await anyio.to_thread.run_sync(call, params.name, params.arguments or {}, abandon_on_cancel=True)
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=not ok)

    return Server("musai", title="MUS+AI", version=VERSION, instructions=catalog.ABOUT, on_list_tools=list_tools, on_call_tool=call_tool)


def main() -> int:
    import anyio
    from mcp.server.stdio import stdio_server

    async def run():
        app = server()
        async with stdio_server() as (reading, writing):
            await app.run(reading, writing, app.create_initialization_options())

    anyio.run(run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
