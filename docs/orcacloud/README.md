# Publishing on OrcaCloud

## Why

OrcaSlicer's **Plugins** dialog shows an image in *Plugin Info* and entries in
*Changelog* only for plugins that come from OrcaCloud ("Subscribed" or "Mine").
Every plugin that shows them there was installed from OrcaCloud; none carries
them in its package. For a plugin installed from a local file both stay empty
(`src/slic3r/plugin/PluginDescriptor.hpp`: the thumbnail is the "Cloud
main_image … empty for local plugins", the changelog is the "Cloud release
changelog"), and OrcaSlicer only merges cloud data into a plugin whose key is
the OrcaCloud id, that is, one installed from OrcaCloud.

So: publish once on OrcaCloud, connect this repository, and every GitHub
release publishes the new version there, with its changelog.

## First publication (once, on your OrcaCloud account)

1. Sign in at <https://cloud.orcaslicer.com> (or from OrcaSlicer's menu).
2. **Plugins > Shared Plugins**, then the **+** button (bottom right).
3. Upload the wheel **renamed with a target suffix**, as OrcaCloud requires:
   `orca_svg_multicor_any.whl` (the same file as
   `orca_svg_multicor-<version>-py3-none-any.whl` from the GitHub release).
4. Fill in:

   | Field | Value |
   | --- | --- |
   | Name | SVG Multicolor |
   | Plugin image | `cover.png` in this folder (320 × 320) |
   | Description | `DESCRIPTION.md` in this folder |
   | Version | the version of the file you uploaded |
   | Plugin type | Script (it also adds a page next to Prepare/Preview) |
   | Changelog | `python tools/cloud_notes.py <version>`: that version's notes as plain text, English and Portuguese |
   | Tags | utility, workflow, multicolor, svg |
   | Public | on, to appear in the Plugin Hub |

   Screenshots go in the **description**: the editor's image button uploads
   them (PNG, JPG, WEBP or GIF, up to 2 MB each), or paste the description
   below, which shows the images of this repository. OrcaSlicer's Plugins
   dialog shows only the plugin image; the screenshots appear on the plugin's
   page on OrcaCloud (Plugin Hub). `docs/` has each one in English and in
   Portuguese (`*-pt_BR.png`).
5. Save. Then **Edit plugin > GitHub publishing**, enter
   `opoeta/orca-svg-multicor` and **Connect**.
6. In the GitHub repository: **Settings > Secrets and variables > Actions >
   Variables**, add `ORCACLOUD_PUBLISH` = `true`. From then on:
   - pushing a tag `vX.Y.Z` tests and builds the plugin and leaves a **draft
     release** with the wheel and the notes (`CHANGELOG.md` and
     `CHANGELOG.pt-BR.md`), `.github/workflows/release.yml`;
   - **publishing the draft** (on GitHub, or
     `gh release edit vX.Y.Z --draft=false`) releases it and publishes it on
     OrcaCloud, `.github/workflows/publish-orcacloud.yml`, with the notes as
     plain text (`tools/cloud_notes.py`): OrcaSlicer's Changelog tab shows
     them as they are, Markdown included. OrcaCloud only
     accepts runs started by a published release, and a release published by
     a workflow's own token starts no workflow: that is why a person publishes
     the draft.

   The version must be higher than the one already on OrcaCloud. OrcaCloud
   answers 201 when it publishes, 401 when the run does not come from a
   published release of the connected repository, and a version error when it
   already has that version. To try again, turn the release back into a draft
   and publish it again.
7. In OrcaSlicer, **delete the locally installed copy** (both would load the
   same Python package), then subscribe to the plugin in the Plugin Hub and
   activate it in **File > Plugins**.

## Description

Paste [`DESCRIPTION.md`](DESCRIPTION.md) (English, Portuguese, Spanish, French,
Italian, Russian, Chinese). Its images are served from the `main` branch.
