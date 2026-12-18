# Scheduling the Embassy Updater on Windows (Task Scheduler)

This repository includes a PowerShell helper to register a Windows Scheduled Task
that will run the update script every 24 hours.

Files:
- `tools/install_update_task.ps1` — PowerShell script to install/remove the scheduled task.

How it works
- The scheduled task runs the project's `tools/update_embassy_data.py` using the virtualenv Python located at `.venv\Scripts\python.exe` (falls back to `python` if not found).
- By default the task is scheduled to run daily at 03:00 local time.

Install the task (default 03:00):

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\tools\install_update_task.ps1 -Action install
```

Install the task at a different time (e.g., 02:00):

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\tools\install_update_task.ps1 -Action install -Time '02:00'
```

Remove the task:

```powershell
.\tools\install_update_task.ps1 -Action remove
```

Alternative: create the task with schtasks.exe directly (no PowerShell cmdlets):

```powershell
schtasks /Create /SC DAILY /TN "EmbassyDataUpdater" /TR ""C:\Users\gelai\OneDrive\Documents\embassy_map\.venv\Scripts\python.exe" "C:\Users\gelai\OneDrive\Documents\embassy_map\tools\update_embassy_data.py"" /ST 03:00 /F
```

Notes & recommendations
- Use the virtualenv Python maintained in this repo for reproducibility. If `.venv\Scripts\python.exe` is not found the installer will use the system `python` on the PATH.
- The updater may take some time when it has to crawl many regions. Consider scheduling the task for a low-traffic time (03:00 is a sensible default).
- The updater writes backups to `tools/backups` before replacing `embassy_data.json` (unless run with `--dry-run`).

Troubleshooting
- If the task runs but the JSON isn't updated: run the updater manually to inspect logs:

```powershell
.venv\Scripts\python.exe .\tools\update_embassy_data.py
```

- If you prefer the app to refresh itself automatically instead of using Task Scheduler, reply and I can add an in-app scheduler (non-blocking) using APScheduler.
