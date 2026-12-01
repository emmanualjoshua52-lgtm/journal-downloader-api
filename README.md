# Journal Issue Downloader API (Render)

Python FastAPI backend for metadata discovery and legal open-access PDF resolution.

## Deploy on Render
1. Put the contents of this folder in a GitHub repository (the `render.yaml` and `main.py` must be at repository root).
2. In Render, choose **New + → Blueprint** and connect the repository.
3. Review the Blueprint. Choose the **Free** plan if offered and deploy.
4. Render will create `journal-downloader-api`. Copy its public URL, e.g. `https://journal-downloader-api.onrender.com`.
5. Open the service's **Environment** page and set `CROSSREF_MAILTO` to a contact email. Optionally set `UNPAYWALL_EMAIL` to the same email. Save and allow a redeploy.
6. Test `https://YOUR-SERVICE.onrender.com/health`. It should return `{"ok":true,...}`.

## API
- `GET /health`
- `POST /api/analyze` JSON:
  `{"url":"https://publisher.example/issue/...","journal_title":"Journal title","volume":"6","issue":"5","contact_email":"you@example.com"}`
- `GET /api/pdf?url=<public-OA-PDF-URL>`

## Notes and limits
- Publisher issue pages may deny automated access. The backend then tries Crossref metadata if a journal title, volume and issue can be identified or entered manually.
- OpenAlex is used to locate open-access PDF locations. Unpaywall DOI lookup is an optional fallback when `UNPAYWALL_EMAIL` is configured. Unpaywall's old search endpoint is not used.
- This software does not bypass paywalls, login requirements, CAPTCHAs, DRM, or publisher restrictions.
- Crossref metadata is incomplete for some journals; results can be missing or misordered. The generic issue-page parser is best-effort, not universal publisher support.
- Render free services sleep after inactivity and have ephemeral filesystems. This design sends PDF bytes to the browser and performs the merge there, so no persistent backend disk is required. Large PDFs may exceed memory/transfer limits.
- Restrict use to content you are authorized to download. Respect publisher terms and article licences.
