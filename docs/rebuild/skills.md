# Versioned skills (#18)

A skill is a named, versioned block of instructions, with the tools it needs. It is
written once and used by every entry point (chat, automations, mail, ...), instead of
being copied into each thread type's instructions. Code: `src/handler/runtime/skills.py`.

## Where skills come from

- **Catalog.** Integrations ship skills: `Integration.skills()` returns
  `SkillManifest`s, usually `skills.load_manifest(<yaml>)`. The registry collects
  them per tenant (`LoadedIntegrations.skills`, `skill_catalog()`), refusing a skill
  name two integrations both ship and a version listed twice. The runtime ships no
  skills of its own: domain text stays in the integration. Sample manifest:
  [skills-sample.yaml](skills-sample.yaml).
- **Manifest fields:** `name` (`[a-z][a-z0-9_-]*`), `version` (`1`, `1.2` or
  `1.2.3`), `title`, `description`, `instructions`, `thread_types` (empty: all),
  `tools` (required tool names; `gmail_*` matches a prefix), `default_enabled`
  (false unless set). Unknown fields are refused, so a manifest can't carry grants,
  risk or trust.
- **Selection.** The tenant's `skills` settings section (the usual authenticated
  API: `GET/PUT /api/settings/skills`, `/history`, `/rollback`; writes need an
  admin):

  ```json
  {"overrides": {"meeting-notes": {"version": "1.0"},
                 "weekly-digest": {"enabled": true, "thread_types": ["automation"]}}}
  ```

  `GET` also returns `catalog` (every skill with its versions, default version and
  default state) and `defaults` (what each skill resolves to with no override).

## Precedence

Per skill, for a run of thread type T:

1. **Version:** the override's `version`, else the newest version in the catalog.
   A pinned version the integration no longer ships falls back to the newest (a
   WARNING `pinned skill version missing` is logged); saving such a pin is refused.
2. **Enabled:** the override's `enabled`, else the manifest's `default_enabled`.
3. **Thread types:** T must be in the manifest's `thread_types` (when it lists
   any) and in the override's `thread_types` (when set). An override can only
   narrow: naming a type the version doesn't list is refused.
4. **Tools:** every tool in `tools` must be in the run's tool inventory, which the
   gateway computes from grants, the plan and connector capabilities. If one is
   missing, or the inventory isn't known, the skill is left out.

Enabled skills go into the stable instructions after the thread type's guidance, one
component each (`skill.<name>`, `# Skill: <name> (v<version>)`). They change only
with settings and the tool inventory, so prompt caching is unaffected.

## Validation and rollback

A save is validated twice: by the pydantic model (no unknown fields, valid names
and versions) and against the tenant's catalog (known skill, known version,
thread types a subset). Either failure is a 422, and nothing is stored. Rollback
goes through the same save, so rolling back to a selection the catalog no longer
satisfies is also a 422. Every save is a new settings version, as for the other
sections.

## What skills can't do

- **Change permissions.** `tools` is a requirement, not a grant. The gateway never
  reads skills: each call is decided from the `grants` section and the plan as
  before. Neither the manifest nor the settings have a field for grants, risk or
  trust.
- **Be installed by content.** Skills are resolved from the catalog and the settings
  only. Events, messages, emails and tool results are never consulted, and no agent
  tool writes the `skills` section.
- **Cross tenants.** Each tenant's catalog comes from its own enabled integrations,
  and its selection from its own settings store.

## Per-run record

When a run uses any skill, its first step is a `skills` step (`StepKind.SKILLS`)
with `data = {"skills": [{name, version, source, integration}], "settings_version"}`.
`source` is `override` when the tenant set anything for that skill, else `default`.
The `run skills` log line carries the same data.

## Crontal provisioning and upgrades (#24)

On a [registry host](tenant-registry.md), first create the merchant with
`PUT /platform/tenants/{merchant_id}` and include `crontal` in its integrations.
For an existing enabled tenant with Crontal, go straight to the install request.
Use the host root and the registry's merchant ID. Only the provisioning service
holds `HANDLER_PLATFORM_KEY`. Tenant admin keys and user tokens cannot install.

```http
PUT /platform/tenants/42/crontal/skills HTTP/1.1
Authorization: Bearer <HANDLER_PLATFORM_KEY>
Content-Type: application/json

{"skills":[{"name":"example-notes","version":"1.0","default_enabled":true,
            "thread_types":["chat","mail"],"tools":["memory_save"],
            "instructions":"Summarize the supplied notes in two sentences."}]}
```

Send a JSON object with a parsed array of the manifest entries described above.
The response is HTTP 200 with `{"merchant_id":42,"installed":1}`. The count
covers only new versions. An identical retry returns zero and writes nothing.
Installation is explicit per tenant. The private catalog persists in that
tenant's versioned store outside the public settings sections.

Install before saving overrides. To upgrade, repeat the request with version
`1.1` and the new text. Subsequent runs pick the highest version unless pinned.
Omitted versions remain available for replay. Existing overrides stay intact.
To hold or restore the old version, save
`{"overrides":{"example-notes":{"version":"1.0"}}}` through the settings API,
preserving other overrides. No restart is needed. Inspect the versions with
`GET /api/settings/skills`. Installation never grants a required tool.

Errors leave the entire batch unapplied.

- 401 for invalid platform credentials and 404 for an unknown merchant.
- 422 for invalid JSON or manifest fields, including permission fields.
- 409 for a disabled tenant, unavailable Crontal integration, catalog collision,
  or changed content at an existing version (including aliases like 1 and 1.0).
  Publish changes under a fresh version. On a concurrent write conflict, retry
  the same request.
