# Privacy Policy — Pi Air Radar

**Last updated:** December 22, 2026

Pi Air Radar is a self-hosted, personal-use dashboard application running locally on a user's own Raspberry Pi display.

## Data Collected and Stored
- **No external servers or analytics:** Pi Air Radar does not operate any central server, analytics, telemetry, or advertising services.
- **Google Nest / Device Access (optional):** When the owner explicitly links their own Google Device Access project, OAuth tokens are stored **solely on the owner's local Raspberry Pi** (file mode `0600`). Camera event metadata (room name, event type, timestamp) is held temporarily in memory only to display on-screen alerts, and live WebRTC video streams connect directly between Google and the owner's local browser without being recorded or uploaded elsewhere.
- **Other optional integrations:** Local network credentials (such as a UniFi API key) and display settings are stored exclusively in the owner's local configuration file (`0600`).

## Data Sharing
Pi Air Radar does **not** sell, transfer, share, or disclose any user or Google account data to third parties.

## Revoking Access & Deleting Data
You may revoke Google account access at any time at <https://myaccount.google.com/permissions> and remove all locally stored tokens by deleting `data/nest-credentials.json` on the Raspberry Pi.

## Contact
For questions regarding this personal-use project, open an issue in this repository.
