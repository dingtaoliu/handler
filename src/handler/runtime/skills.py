"""Versioned reusable skills: instructions an integration ships, a tenant selects.

A skill is a named, versioned block of instructions plus the tools it needs
(docs/rebuild/skills.md). Integrations supply the catalog (`Integration.skills()`,
usually loaded from a YAML manifest with `load_manifest`); the runtime holds no
domain skills of its own. A tenant picks which skills run and at which version
through the `skills` settings section (the authenticated settings API, with its
history and rollback).

Precedence, per skill and thread type:
1. the tenant's override in `skills.overrides[<name>]` (enabled, version,
   thread_types) when set;
2. the manifest's defaults (`default_enabled`, every listed thread type);
3. the catalog's default version: the highest version listed.

Skills never change permissions. `tools` only says what a skill needs: a skill whose
tools the run doesn't have is left out (the gateway decides the tool inventory and
every call, from the grants settings and the plan, and reads nothing here). Skill
text comes only from the integration's catalog and an admin's settings, never from
an event, message or tool result, so outside content cannot install a skill.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import AbstractSet, Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

log = logging.getLogger("handler.runtime.skills")

NAME_PATTERN = r"^[a-z][a-z0-9_-]{0,47}$"
VERSION_PATTERN = r"^\d+(\.\d+){0,2}$"


class SkillConfigError(ValueError):
    """A skills manifest or `skills` settings value that doesn't fit the catalog."""


class SkillManifest(BaseModel):
    """One version of a skill, as an integration ships it.

    There is deliberately no field for grants, risk or trust: a skill can only
    narrow where it runs (`thread_types`, `tools`), never widen what a run may do.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(..., pattern=NAME_PATTERN)
    version: str = Field(..., pattern=VERSION_PATTERN)
    title: str = ""
    description: str = ""
    instructions: str = Field(..., min_length=1, max_length=20_000)
    thread_types: tuple[str, ...] = ()  # empty: every thread type
    tools: tuple[str, ...] = ()  # required tool names; 'prefix_*' matches any with the prefix
    default_enabled: bool = False

    @field_validator("instructions")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("instructions must not be blank")
        return value.strip()

    @property
    def key(self) -> tuple[str, tuple[int, ...]]:
        return self.name, version_key(self.version)


def version_key(version: str) -> tuple[int, ...]:
    parts = tuple(int(p) for p in version.split("."))
    return parts + (0,) * (3 - len(parts))


class SkillBundle(BaseModel):
    """Parsed integration manifest, with the same entries as the YAML catalog."""

    model_config = ConfigDict(extra="forbid")
    skills: list[SkillManifest]

    @field_validator("skills")
    @classmethod
    def _valid_versions(cls, entries: list[SkillManifest]) -> list[SkillManifest]:
        for entry in entries:
            version_key(entry.version)
        return entries


def load_manifest(path: Path | str) -> list[SkillManifest]:
    """Skills from a YAML manifest: `skills: [{name, version, instructions, ...}]`."""
    data = yaml.safe_load(Path(path).read_text()) or {}
    if not isinstance(data, dict) or not isinstance(data.get("skills"), list):
        raise SkillConfigError(f"{path}: expected a top-level 'skills' list")
    try:
        return [SkillManifest.model_validate(entry) for entry in data["skills"]]
    except ValueError as exc:
        raise SkillConfigError(f"{path}: {exc}") from exc


@dataclass(frozen=True)
class ResolvedSkill:
    """A skill that applies to a run, at the version it runs with."""

    name: str
    version: str
    instructions: str
    source: str  # "default" (manifest and catalog defaults), "override" or "rule"
    integration: str = ""

    def record(self) -> dict[str, str]:
        return {"name": self.name, "version": self.version, "source": self.source,
                "integration": self.integration}


class SkillCatalog:
    """Every version of every skill one tenant's integrations ship."""

    def __init__(self, skills: Iterable[tuple[str, SkillManifest]] = ()) -> None:
        self._versions: dict[str, dict[str, SkillManifest]] = {}
        self._owner: dict[str, str] = {}
        for integration, skill in skills:
            owner = self._owner.setdefault(skill.name, integration)
            if owner != integration:
                raise SkillConfigError(f"skill {skill.name!r} from {integration!r} duplicates "
                                       f"one from {owner!r}")
            versions = self._versions.setdefault(skill.name, {})
            if any(version_key(v) == version_key(skill.version) for v in versions):
                raise SkillConfigError(f"skill {skill.name!r} lists version "
                                       f"{skill.version} twice")
            versions[skill.version] = skill

    def __bool__(self) -> bool:
        return bool(self._versions)

    def names(self) -> list[str]:
        return sorted(self._versions)

    def versions(self, name: str) -> list[str]:
        return sorted(self._versions.get(name, {}), key=version_key)

    def default(self, name: str) -> SkillManifest:
        return self._versions[name][self.versions(name)[-1]]

    def get(self, name: str, version: str | None = None) -> SkillManifest | None:
        versions = self._versions.get(name)
        if not versions:
            return None
        if version is None:
            return self.default(name)
        return next((s for v, s in versions.items() if version_key(v) == version_key(version)),
                    None)

    def describe(self) -> list[dict[str, Any]]:
        """The catalog as the settings API lists it (no instruction text per version)."""
        out = []
        for name in self.names():
            default = self.default(name)
            out.append({
                "name": name, "integration": self._owner[name],
                "title": default.title or name, "description": default.description,
                "default_version": default.version, "default_enabled": default.default_enabled,
                "thread_types": list(default.thread_types), "tools": list(default.tools),
                "versions": [{"version": v, "title": s.title, "description": s.description,
                              "thread_types": list(s.thread_types), "tools": list(s.tools)}
                             for v in self.versions(name)
                             for s in [self._versions[name][v]]],
            })
        return out

    def defaults_value(self) -> dict:
        """What every skill resolves to with no override (the section's `defaults`)."""
        return {"overrides": {name: {"enabled": self.default(name).default_enabled,
                                     "version": self.default(name).version,
                                     "thread_types": list(self.default(name).thread_types)}
                              for name in self.names()}}

    def validate_settings(self, value: dict) -> None:
        """Raise SkillConfigError for an override the catalog can't satisfy."""
        errors = []
        for name, override in (value.get("overrides") or {}).items():
            if name not in self._versions:
                errors.append(f"unknown skill {name!r}")
                continue
            version = override.get("version")
            skill = self.get(name, version)
            if skill is None:
                errors.append(f"skill {name!r} has no version {version!r} "
                              f"(available: {', '.join(self.versions(name))})")
                continue
            narrowed = override.get("thread_types")
            if narrowed is not None and skill.thread_types:
                extra = sorted(set(narrowed) - set(skill.thread_types))
                if extra:
                    errors.append(f"skill {name!r} v{skill.version} does not apply to "
                                  f"thread types {extra} (it lists {list(skill.thread_types)})")
        if errors:
            raise SkillConfigError("; ".join(errors))

    def resolve(self, value: dict, *, thread_type: str,
                available_tools: AbstractSet[str] | None) -> list[ResolvedSkill]:
        """The skills a run of `thread_type` uses, with their effective versions.

        `available_tools` is the run's tool inventory from the gateway. A skill whose
        tools are missing is skipped, and so is one that needs tools when the
        inventory isn't known (None). A skill never adds tools.
        """
        overrides = value.get("overrides") or {}
        out = []
        for name in self.names():
            override = overrides.get(name) or {}
            skill = self.get(name, override.get("version"))
            if skill is None:
                # A pinned version the integration no longer ships: run the
                # catalog's default rather than nothing or an unvetted guess.
                log.warning("pinned skill version missing; using the default",
                            extra={"skill": name, "version": override.get("version")})
                skill = self.default(name)
            enabled = override.get("enabled")
            if enabled is None:
                enabled = skill.default_enabled
            if not enabled:
                continue
            # An override only narrows the manifest's thread types ([] = none).
            narrowed = override.get("thread_types")
            if narrowed is not None and thread_type not in narrowed:
                continue
            if skill.thread_types and thread_type not in skill.thread_types:
                continue
            if skill.tools and (available_tools is None or not all(
                    _has_tool(req, available_tools) for req in skill.tools)):
                continue
            overridden = any(override.get(k) is not None
                             for k in ("enabled", "version", "thread_types"))
            source = "override" if overridden else "default"
            out.append(ResolvedSkill(skill.name, skill.version, skill.instructions, source,
                                     self._owner[name]))
        return out


    def resolve_named(self, value: dict, name: str, *, thread_type: str,
                      available_tools: AbstractSet[str] | None,
                      ) -> tuple[ResolvedSkill | None, str]:
        """The skill an event rule names (event_rules.py), or None and why not.

        The rule is the owner's explicit choice, so `default_enabled` doesn't
        apply; the tenant's override still pins the version and can switch the
        skill off (`enabled: false`) or narrow its thread types. The manifest's
        thread types and required tools apply as in `resolve`.
        """
        if name not in self._versions:
            return None, f"skill {name!r} is not in this workspace's catalog"
        override = (value.get("overrides") or {}).get(name) or {}
        skill = self.get(name, override.get("version")) or self.default(name)
        if override.get("enabled") is False:
            return None, f"skill {name!r} is turned off in the skills settings"
        narrowed = override.get("thread_types")
        if ((narrowed is not None and thread_type not in narrowed)
                or (skill.thread_types and thread_type not in skill.thread_types)):
            return None, f"skill {name!r} v{skill.version} does not apply to {thread_type} runs"
        if skill.tools and (available_tools is None or not all(
                _has_tool(req, available_tools) for req in skill.tools)):
            return None, (f"skill {name!r} v{skill.version} needs tools this run doesn't "
                          f"have ({', '.join(skill.tools)})")
        return ResolvedSkill(skill.name, skill.version, skill.instructions, "rule",
                             self._owner[name]), ""


def _has_tool(requirement: str, available: AbstractSet[str]) -> bool:
    if requirement.endswith("*"):
        prefix = requirement[:-1]
        return any(tool.startswith(prefix) for tool in available)
    return requirement in available


def skill_prompt(skill: ResolvedSkill) -> str:
    return f"# Skill: {skill.name} (v{skill.version})\n{skill.instructions}"


def skill_component_key(skill: ResolvedSkill) -> str:
    return "skill." + re.sub(r"[^a-z0-9_-]", "_", skill.name)
