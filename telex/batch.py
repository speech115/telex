import asyncio
import json

from . import local

MOST = 10


def shares(sizes: list[int], room: int) -> list[int]:
    given = [0] * len(sizes)
    for done, i in enumerate(sorted(range(len(sizes)), key=sizes.__getitem__)):
        given[i] = min(sizes[i], room // (len(sizes) - done))
        room -= given[i]
    return given


def surely(room: int, calls: int) -> int:
    return (room - 100 * calls) // calls - 100


async def ask(server, readers: set[str], calls: list[dict], fit, room: int) -> list[dict]:
    async def one(call: dict) -> dict:
        tool, args = str(call.get("tool")), call.get("args") or {}
        whose = {"account": args["account"]} if isinstance(args, dict) and args.get("account") else {}
        if tool not in readers:
            return {"tool": tool, "error": f"not done: a batch only reads, with {', '.join(sorted(readers))}"}
        try:
            text = local.said(await server.call_tool(tool, args))
            return {"tool": tool} | whose | {"result": json.loads(local.bare(text))}
        except Exception as e:  # noqa: BLE001
            return {"tool": tool, "error": local.bare(str(e))}

    done = await asyncio.gather(*map(one, calls))
    whole = [len(json.dumps(x, ensure_ascii=False, separators=(",", ":"))) for x in done]
    for x, size, most in zip(done, whole, shares(whole, room - 100 * len(done)), strict=True):
        if size > most and "result" in x:
            x["result"], cut = fit(x["result"], most - 100)
            x |= {"truncated": cut} if cut else {}
    return done
