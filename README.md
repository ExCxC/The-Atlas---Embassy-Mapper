# The Atlas — NationStates Embassy Explorer

Code created by East Tumandelstopia on Nationstates. Check out my [NationStates profile](https://www.nationstates.net/nation=east_tumandelstopia) and [Discord](https://discord.com/users/1509672527952085205) for more info.

**The Atlas** is a friendly, offline-first map of NationStates embassies. It shows how
regions are connected by embassies as an easy-to-read, interactive network with a dark
"diplomatic" look, instant region search, and filters for different connection types.
It runs entirely on your own computer, which means you dont need an account, no  need for a website, and no data sent anywhere unless you explicitly ask for a live refresh.

---

## What It Is

Think of The Atlas as a **digital atlas of region diplomacy**:

- Pick any region and see which regions it has embassies with — and which regions
  have embassies with it.
- Click through the map to expand outward from one region to its neighbours.
- Filter connections (mutual embassies, one-way embassies, historical connections,
  inactive regions) and switch between saved snapshots of the data.
- It all happens in your normal web browser (Chrome, Edge, Firefox, Safari, etc.)
  using a tiny web page that runs on your computer.

The Atlas is **read-only by default**: opening it never contacts NationStates and
never changes your saved data.

---

## How It Works 

- **Saved snapshots.** NationStates embassy data is stored locally as numbered
  snapshots called **"generations"** (for example, `gen-000096`). The Atlas reads
  these snapshots, so it starts fast and keeps working even if NationStates is
  slow or offline.
- **Instant local search.** When you type a region name in the search box, The Atlas
  looks through the saved snapshot already on your computer. It never asks
  NationStates for each keystroke, so searching can't overload their servers.
- **Refreshes are optional and always manual.** Live updates only happen if you
  click one of the refresh buttons and if you've set up your own contact string
  called `NATIONSTATES_USER_AGENT` (explained below). Even then, a refresh creates
  a **new** generation and leaves your older ones untouched. If a refresh fails or
  you never enable it, your existing data stays exactly as it is.

---

## What You Need First

You need two things: **Python** (the program that runs the app) and a **terminal**
(the text window where you type commands).

### 1. Install Python (Windows)

1. Go to <https://www.python.org/downloads/> and download the latest Python for
   Windows. The Atlas needs **Python 3.10 or newer**. 
2. Start the installer.
3. **Important:** on the first installer screen, tick the box that says
   **"Add python.exe to PATH"** (sometimes shown as **"Add Python to PATH"**).
   This lets you type `python` in a terminal and have it actually work. If you didnt read this part and you missed the box, reinstall python once more to restart.
4. Click **Install Now** and wait for it to finish.

> "PATH" is simply the list of places Windows looks in when you type a program name.
> Ticking that box puts Python on the list for you.

To check it worked, open a new PowerShell window (press the **Windows** key, type
`PowerShell`, and press **Enter**) and run:

```powershell
python --version
```

You should see something like `Python 3.13.7`. If you see an error instead, see
[Troubleshooting](#troubleshooting) below.

### 2. Open the project folder in PowerShell

1. Open **File Explorer** and find the `embassy_map` folder (it contains files such as
   `embassy_dash.py`, `requirements.txt`, `assets`, and `state`).
2. Click on the address bar at the top of File Explorer, type `powershell`, and press
   **Enter**. A PowerShell window opens, already pointed at that folder.
   *(Alternatively, open PowerShell from the Start menu and use `cd` as shown below.)*

If you opened PowerShell from the Start menu instead, type `cd` followed by the full
path to your folder, then press **Enter** — for example:

```powershell
cd "C:\path\to\embassy_map"
```

Replace `C:\path\to\embassy_map` with the real path on your computer (keep the
quotes). The `cd` command means "change directory" — it moves your terminal into that
folder.

To confirm you're in the right place, run:

```powershell
dir
```

You should see `embassy_dash.py` and `requirements.txt` in the list.

---

## Step-by-Step: How to Run It

Make sure your PowerShell window is open in the `embassy_map` folder (see above).
Then copy and paste each command below, one at a time, pressing **Enter** after each.

### Step 1 — Go to the project folder

```powershell
cd "C:\path\to\embassy_map"
```

Replace the path with your real folder path (keep the quotes). If you already used
the File Explorer trick above, your window is already there and you can skip this
step.

### Step 2 — Install the required packages

The project includes a `requirements.txt` file that lists the free Python building
blocks The Atlas needs (Dash, Plotly, NetworkX, and friends). Install them with:

```powershell
python -m pip install -r requirements.txt
```

This may take a minute or two depending on your device. Wait until you see your cursor again. 
You only need to do this **once** and after that the packages stay installed.

> If `python` isn't recognised, try the same command with `py` instead:
> `py -m pip install -r requirements.txt`.

### Step 3 — Start The Atlas

```powershell
python embassy_dash.py
```

Wait while it starts. The first launch can take a little while because the saved
snapshot has to be loaded into memory. When it's ready, the terminal will show a
message like:

```text
Dash is running on http://127.0.0.1:8050/
```

Leave this terminal window open — closing it stops program.

### Step 4 — Open it in your browser

Open your web browser and go to:

<http://127.0.0.1:8050/> 

You can also copy the address printed in the terminal (the `http://127.0.0.1:8050/`
part) and paste it into the browser's address bar. 

Another method is by holding Ctrl and clicking the link in the terminal window, which should open it in your default browser.

### Step 5: How to stop it

Click inside the PowerShell window and press **Ctrl+C** (hold **Ctrl** and press
**C**). You can then close the window. Closing the terminal window also stops The
Atlas.

### Step 5: A quick tour of the controls

- **Search box** — type part of a region name (for example `testregionia`). A list of
  matching regions appears as you type. Click one, then click **Select / Expand**.
  (The box starts empty until you type — that's on purpose.)
- **Select / Expand** — show the chosen region and its embassy connections.
- **Click a region on the graph** — focus on it and expand its connections.
- **Back (focus)** — move focus back one step along your route (the map keeps your
  expanded regions).
- **Reset** — clear the map and start over.
- **Connections / filters** — tick or untick **Mutual**, **One-way**, **Historical**,
  and **Include inactive regions** to control what is shown.
- **Generation** — pick which saved snapshot of the data you want to look at.
- **Reload generation** — re-read the saved snapshots from the `state` folder (useful
  after a refresh creates a new one).
- **Refresh Status** — shows what the optional background refresh worker is doing,
  or that nothing is running.

> The `state` folder (next to `embassy_dash.py`) holds the saved snapshots, so keep
> it with the project. Nothing in it is changed just by looking at the map.

---

## Optional: Enabling Live Refreshes

You only need this section if you want The Atlas to fetch fresh data from
NationStates itself. Without it, everything works fine with your saved snapshots.

### Why NationStates asks for `NATIONSTATES_USER_AGENT`

`NATIONSTATES_USER_AGENT` is a short **contact string** you provide so that
NationStates (and their technical team) can see who is making the requests. It is
like writing your return address on an envelope: a short app name plus a way to
reach you. NationStates asks API users to identify themselves this way, and The
Atlas refuses to make live requests unless you provide a descriptive value that
doesn't look like a placeholder.

The value is **not saved by The Atlas** and is never written into the program. It
only exists for the PowerShell window where you set it, so you'll set it again each
time you open a new window.

### Set it in PowerShell (same window as the app)

Copy and paste this line, replacing the part in quotes with your own description
(a region or nation name, a site address, or whatever way you prefer to be
identified — **don't use an obvious placeholder**):

```powershell
$env:NATIONSTATES_USER_AGENT = "AtlasExplorer/1.0 (contact: your-nation-name or site URL)"
```

Then start The Atlas in that **same** PowerShell window:

```powershell
python embassy_dash.py
```

Once it's running, the refresh buttons become usable:

- **Start queue refresh** — asks NationStates for fresh embassy data for regions
  already waiting in the local queue.
- **Start full refresh (dump + queue)** — first checks NationStates' daily world
  dump for new or missing regions, then processes the queue.
- **job limit** (the small number box) — optionally cap how many queued regions are
  refreshed in one run.

Live refreshes take time (they politely pace their requests), progress is shown in
the **Refresh Status** box, and the result becomes a new generation you can pick in
the **Generation** drop-down after clicking **Reload generation**. If you haven't
set `NATIONSTATES_USER_AGENT`, those buttons simply won't start a live fetch and
will tell you so; the rest of The Atlas stays fully usable.

To clear the contact string from the current window later, run:

```powershell
Remove-Item Env:NATIONSTATES_USER_AGENT
```

---

## Troubleshooting

**1. `'python' is not recognized as an internal or external command...`**

Python isn't on Windows' PATH list. Re-run the Python installer, choose **Modify**
or **Repair**, and make sure **"Add python.exe to PATH"** is ticked, then close and
reopen PowerShell. As a quick workaround, try `py embassy_dash.py` (or
`py -m pip install -r requirements.txt`) instead of `python`.

**2. Nothing opens in my browser.**

The Atlas doesn't launch a browser automatically. Open Edge/Chrome/Firefox yourself
and type `http://127.0.0.1:8050/` into the address bar, then press Enter. Make sure
the PowerShell window is still open and shows "Dash is running".

**3. The search box looks empty and nothing is listed until I type.**

That's expected. The search box only shows matches once you type part of a region
name (try a few letters, for example `pacif`). It is not case-sensitive. Pick a
match from the list and click **Select / Expand**.  

**4. The app seems stuck or the page won't load, and the terminal shows an error
about the address/port already being in use (8050).**

An older copy of The Atlas is probably still running. Switch to its PowerShell
window and press **Ctrl+C** (or close that window), then run
`python embassy_dash.py` again. If you're unsure, restarting the computer clears
it too.

**5. It sits on "Loading..." for a long time at first start.**
Give it a little time. Loading the saved snapshot into memory can take a while on
the first launch, especially on slower computers or with very large datasets. The
status bar near the top will say `Loaded generation ... (N regions)` when it's
ready.

**6. The status bar says `Could not load committed generation` (or `No committed generation found`).**
The `state` folder is missing or empty next to `embassy_dash.py`. The Atlas needs
the saved snapshots in `state` to show anything. Make sure you copied the whole
`embassy_map` folder (including `state`) from the original download/backup.

---

## What's in This Folder (for the curious)

You don't need to touch these to use The Atlas; they're just here so you know what
you're looking at.

- `embassy_dash.py` — the program you start; it runs The Atlas in your browser.
- `requirements.txt` — the list of Python packages installed in Step 2.
- `assets/styles.css` — the dark "diplomatic" styling for the page.
- `state/` — saved snapshots (generations), small status files, and old backups.
  **Keep this folder since it's your map data.**
- `embassy_data.json`, `embassy_data.json.bak`, `embassy_data.updated` — older
  local data files kept for the legacy tools and backups.
- `embassy_api/`, `embassy_state/`, `embassy_graph_model.py`,
  `embassy_refresh_worker.py` — the behind-the-scenes helpers that read snapshots,
  build the graph, and (optionally) talk to NationStates.
- `tests/`, `test_embassy_data.py`, `test_request.py` — automated checks used
  during development; not needed to run The Atlas.
- `tools/` — optional helper scripts for advanced use, including the older
  scheduled updater.
- `README.md` — this guide.
