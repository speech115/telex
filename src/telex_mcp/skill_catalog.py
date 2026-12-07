"""Agent Skills over MCP: `io.modelcontextprotocol/skills` extension (SEP-2640).

Each directory under `skills/` holding a SKILL.md is one skill, and every file in it
is a resource `skill://<directory>/<path>` read via resources/read. `skills/list` and
`skills/get` return the skill's frontmatter and manifest matching resources/read bytes
(following python-sdk's `mcp.server.skills` wire shapes for mcp 2.3.0).
"""

import hashlib
import re
from pathlib import Path
from typing import Any, NamedTuple

from mcp.server.context import ServerRequestContext
from mcp.server.extension import Extension, MethodBinding, ResourceBinding
from mcp.server.mcpserver.resources import TextResource
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_PARAMS, PaginatedRequestParams, RequestParams
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

ROOT = Path(__file__).with_name("skills")
TTL_MS = 300_000
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
FIELD = re.compile(r"([a-z][a-z0-9-]*): ([^-?:,\[\]{}#&*!|>'\"%@`\s](?:(?!: | #).)*\S)")


class SkillFile(NamedTuple):
    uri: str
    text: str
    digest: str
    size: int


class Skill(NamedTuple):
    uri: str
    frontmatter: dict[str, str]
    files: tuple[SkillFile, ...]

    def entry(self) -> dict[str, Any]:
        return {
            "uri": self.uri,
            "frontmatter": self.frontmatter,
            "resources": [
                {"uri": f.uri, "digest": f.digest, "size": f.size} for f in self.files
            ],
        }


def parse_frontmatter(text: str) -> dict[str, str]:
    head, end, _ = text.removeprefix("---\n").partition("\n---\n")
    if not text.startswith("---\n") or not end:
        raise ValueError("SKILL.md must open with a --- frontmatter block")
    fields = {}
    for line in head.splitlines():
        if not (match := FIELD.fullmatch(line)):
            raise ValueError(f"frontmatter line is not `key: plain value`: {line!r}")
        fields[match[1]] = match[2]
    return fields


def load(root: Path = ROOT) -> list[Skill]:
    skills = []
    for skill_md in sorted(root.glob("*/SKILL.md")):
        folder = skill_md.parent
        files = []
        for path in sorted(folder.rglob("*")):
            relative = path.relative_to(folder)
            if not path.is_file() or any(
                part.startswith(".") for part in relative.parts
            ):
                continue
            text = path.read_bytes().decode()
            served = text.encode()
            files.append(
                SkillFile(
                    f"skill://{folder.name}/{relative.as_posix()}",
                    text,
                    "sha256:" + hashlib.sha256(served).hexdigest(),
                    len(served),
                )
            )
        frontmatter = parse_frontmatter(
            files[[f.uri for f in files].index(f"skill://{folder.name}/SKILL.md")].text
        )
        name, description = (
            frontmatter.get("name", ""),
            frontmatter.get("description", ""),
        )
        if (
            name != folder.name
            or not NAME.fullmatch(name)
            or len(name) > 64
            or not 1 <= len(description) <= 1024
        ):
            raise ValueError(
                f"{skill_md}: name must equal its directory (a-z, 0-9, -) "
                "and description 1-1024 chars"
            )
        skills.append(Skill(f"skill://{name}/SKILL.md", frontmatter, tuple(files)))
    return skills


class GetSkillParams(RequestParams):
    uri: str


class Skills(Extension):
    """Serves skills/list and skills/get, registering each skill file as a resource."""

    identifier = "io.modelcontextprotocol/skills"

    def __init__(self, skills: list[Skill]):
        self.skills = {skill.uri: skill for skill in skills}

    def resources(self) -> list[ResourceBinding]:
        return [
            ResourceBinding(
                TextResource(
                    uri=f.uri,
                    text=f.text,
                    mime_type="text/markdown"
                    if f.uri.endswith(".md")
                    else "text/plain",
                    name=skill.frontmatter["name"]
                    if f.uri == skill.uri
                    else f.uri.rsplit("/", 1)[1],
                    description=skill.frontmatter["description"]
                    if f.uri == skill.uri
                    else None,
                )
            )
            for skill in self.skills.values()
            for f in skill.files
        ]

    def methods(self) -> list[MethodBinding]:
        return [
            MethodBinding("skills/list", PaginatedRequestParams, self.list_skills),
            MethodBinding("skills/get", GetSkillParams, self.get_skill),
        ]

    async def list_skills(
        self, ctx: ServerRequestContext, params: PaginatedRequestParams
    ) -> dict[str, Any]:
        return cacheable(
            ctx, {"skills": [skill.entry() for skill in self.skills.values()]}
        )

    async def get_skill(
        self, ctx: ServerRequestContext, params: GetSkillParams
    ) -> dict[str, Any]:
        if (skill := self.skills.get(params.uri)) is None:
            raise MCPError(
                code=INVALID_PARAMS, message=f"No skill is served at {params.uri}"
            )
        return cacheable(ctx, {"skill": skill.entry()})


def cacheable(ctx: ServerRequestContext, result: dict[str, Any]) -> dict[str, Any]:
    """Attach cache hints only for >= 2026-07-28 (extensions skip older filtering)."""
    if ctx.protocol_version in MODERN_PROTOCOL_VERSIONS:
        return {**result, "ttlMs": TTL_MS, "cacheScope": "private"}
    return result
