# FBH Forgia changelog

This is a private fork of Forgia. Our versions are the upstream version plus `+fbh.N`
(for example `1.1.3+fbh.1`). `N` restarts at 1 every time we merge a new upstream release.
Upstream's own changes are in `CHANGELOG.md` and are not repeated here.

## 1.1.3+fbh.1 - 2026-12-26

Based on upstream 1.1.3.

**Everything operators read is now in English**

### Changes

- **Build and runtime logs**: the messages written by the builder, backups, upgrades, Git operations,
  the online editor, Odoo handling and the runtime are in English. The "Sviluppo" label is now "Development".
- **API messages**: about 200 error and status messages (accounts, projects, branches, backups, system,
  standby, assistant, mail catcher, registration, SSH) are now written in English. The console translates
  them into Italian, Spanish and French from the English text.
- **Console translation**: the console keeps upstream's Italian-keyed tables untouched and adds English-keyed
  lookups built from them, so new upstream entries keep working. Items already stored in the database in
  Italian (old build messages) still display translated.
- **Registration**: the optional "Register to receive updates" prompt, which would send an Admin's email to the
  original author, is off. `FORGIA_REGISTER_URL` now defaults to empty.
- **Tests**: updated to the English messages. Helper scripts used for the conversion are not part of the repository.

### Not changed yet

- Audit-log detail text and a few internal log lines are still as upstream wrote them.
- Manuals and READMEs are upstream's.

### Upgrading

No settings changes. Rebuild the API container as usual.
