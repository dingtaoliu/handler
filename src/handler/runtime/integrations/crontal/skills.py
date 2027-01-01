"""Tenant-local Crontal catalog. Only platform provisioning supplies additions."""

from ...settings import SettingsService
from ...skills import SkillBundle, SkillCatalog, SkillConfigError
from ..registry import LoadedIntegrations

# Private store section, deliberately absent from the public settings models.
_SECTION = "crontal.skill_manifests"


async def load_skills(settings: SettingsService, integrations: LoadedIntegrations,
                      install: SkillBundle | None = None) -> int:
    """Build a complete catalog before publishing any part of an install."""
    stored = await settings.store.get_settings(_SECTION)
    bundle = SkillBundle.model_validate(stored.value) if stored else SkillBundle(skills=[])
    versions = {entry.key: entry for entry in bundle.skills}
    added = 0
    if install:
        for entry in install.skills:
            previous = versions.get(entry.key)
            if previous is not None:
                if previous != entry:
                    raise SkillConfigError(f"conflicting skill {entry.name} v{entry.version}")
                continue
            versions[entry.key] = entry
            bundle.skills.append(entry)
            added += 1

    catalog = SkillCatalog([*integrations.skills, *(("crontal", s) for s in bundle.skills)])
    if added:
        # Both stores compare the latest version atomically. Postgres also
        # notifies other workers to invalidate this tenant's cached context.
        saved = await settings.store.put_settings(
            _SECTION, bundle.model_dump(mode="json"), updated_by="platform",
            expected_version=stored.version if stored else None)
        if saved is None:
            raise SkillConfigError("concurrent skill install, retry")
    settings.skill_catalog = catalog
    return added
