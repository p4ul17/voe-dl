
# voe-dl

A Python-based downloader for videos hosted on [voe.sx](https://voe.sx).

### 🔄 Release Status

| Source               | Version                                                                  |
|----------------------|--------------------------------------------------------------------------|
| **Upstream**         | [![Upstream Release](https://img.shields.io/github/v/release/p4ul17/voe-dl)](https://github.com/p4ul17/voe-dl/releases) |
| **MPZ-00's Fork**    | [![MPZ-00's Release](https://img.shields.io/github/v/release/MPZ-00/voe-dl)](https://github.com/MPZ-00/voe-dl/releases/latest) |


---

## ⚠️ Always Use the Latest Version

> Voe frequently updates their website to break download scripts.  
> **Make sure you are using the latest version** of `voe-dl` to ensure compatibility.

---

## 📥 How to Use `voe-dl`

### Method 1: Using `voe-dl.exe`

1. **Open Command Prompt**  
   Press `Win + R`, type `cmd`, and press Enter.

2. **Navigate to the folder with `voe-dl.exe`**  
   Example:
   ```cmd
   cd "C:\Users\YourName\Downloads"
   ```

3. **Download a video**
   ```cmd
   voe-dl.exe -u https://voe.sx/yourvideo
   ```

> 📝 You don’t need to add `voe-dl.exe` to your system PATH. Just navigate to the folder in CMD.

---

### Method 2: Running from Python Source Code

1. **Install [uv](https://docs.astral.sh/uv/getting-started/installation/)**  
   A fast Python package/project manager. It installs its own Python if needed, so a separate Python install isn't required.

2. **Clone or download the repository**

3. **Install dependencies**  
   In the project folder:
   ```cmd
   uv sync
   ```

4. **Run the script**
   ```cmd
   uv run voe-dl -u https://voe.sx/yourvideo
   ```
   or equivalently: `uv run python -m voe_dl -u https://voe.sx/yourvideo`

5. **See all options**
   ```cmd
   uv run voe-dl -h
   ```

> Prefer plain `pip`? `pip install .` also works, since dependencies are declared in `pyproject.toml`.

---

## 📄 Command Line Usage

### Download Single Video
```bash
voe-dl -u https://voe.sx/yourvideo
```

### Download from a list (batch)
Create a `links.txt` file:
```
https://voe.sx/xxxxxxx
https://voe.sx/yyyyyyy
```

Run:
```bash
voe-dl -l links.txt
```

### Setting Title in List File
You can specify a custom title for all files by adding a special comment at the start of your list file:
```
#: My Series Title
https://voe.sx/xxxxxxx
https://voe.sx/yyyyyyy
```
This title will be used when combined with `--numbering` instead of the `--name` argument.

### Custom File Naming
Set a custom name for downloaded files:
```bash
voe-dl -u https://voe.sx/yourvideo --name "MyVideo"
```

With episode numbering (extracts S##E## from URL or numbers sequentially):
```bash
voe-dl -l links.txt --name "ShowName" --numbering
```
This creates files like: `ShowName_S01E01.mp4`, `ShowName_S01E02.mp4`, etc.

If you use `--numbering` without `--name`, it defaults to "Episode":
```bash
voe-dl -l links.txt --numbering
```
Creates: `Episode_S01E01.mp4`, `Episode_S01E02.mp4`, etc.

### Parallel Downloads
Set the number of parallel workers (default is 4):
```bash
voe-dl -l links.txt -w 8
```

### Dry Run Mode
Test the download process without actually downloading:
```bash
voe-dl -l links.txt --dry-run
```

### Aborting Downloads
Press `Ctrl+C` to gracefully abort downloads. You'll be prompted to either:
- **Keep** `.part` files to resume later
- **Delete** `.part` files to start fresh next time

### Piped Output
When stdout is piped, `voe-dl` resolves the video and prints only the direct download link instead of downloading it:
```bash
voe-dl -u https://voe.sx/yourvideo | xargs -I{} wget {}
```
To download normally even when stdout is piped, pass `--no-pipe` or set `VOE_DL_NO_PIPE=1`:
```bash
voe-dl -u https://voe.sx/yourvideo --no-pipe 2>&1 | tee download.log
```

---

## 📂 Output

Downloaded videos will be saved in the same folder where you run the command.
But this can be changed using the `-d` option to specify a target directory.
```bash
voe-dl -d downloads
```
Attention: The target directory must be existent when running the script

Use `--temp-dir` to keep incomplete `.part`/`.ytdl` files out of the output
directory; they are moved to the output directory only when the download
finishes:
```bash
voe-dl -u https://voe.sx/yourvideo -d downloads --temp-dir downloads/.temp
```

---

## 🌐 Web UI & Download Queue (Docker / Synology DSM)

For headless use (for example on a Synology NAS) `voe-dl` includes a small web
interface with a persistent download queue. Jobs survive restarts, interrupted
downloads are resumed, and every job shows live progress, its log, and
cancel/retry/remove actions.

Incomplete files (`.part`, `.ytdl`, HLS fragments and other intermediate
yt-dlp files) are kept in the temp directory, which defaults to `/data/tmp`
(inside the `/data` mount). Only fully finished videos are moved to
`/downloads`, so the output folder never contains half-written files. Set
`VOE_DL_TEMP_DIR` to change the location; leftover files in the temp folder
can be deleted whenever no download is running.

> **Note:** This is not a Synology Download Station plugin. Download Station
> only accepts direct download URLs, while voe.sx links have to be resolved
> with browser-like headers first. The container resolves and downloads the
> video itself and saves it to the mounted downloads folder, where File Station
> and DSM media apps can use it.

### Run with Docker

The included GitHub Actions workflow publishes multi-arch images
(`linux/amd64`, `linux/arm64`) to `ghcr.io/<repository-owner>/voe-dl:latest`:

```bash
docker run -d \
  --name voe-dl \
  --restart unless-stopped \
  -p 8080:8080 \
  -v /volume1/docker/voe-dl/downloads:/downloads \
  -v /volume1/docker/voe-dl/data:/data \
  ghcr.io/p4ul17/voe-dl:latest
```

Or build and run it from this repository with Docker Compose:

```bash
docker compose up -d --build
```

Then open `http://<host>:8080`.

### Synology DSM (Container Manager)

1. Create the folders `docker/voe-dl/downloads` (finished videos) and
   `docker/voe-dl/data` (queue state) in a shared folder, e.g. under
   `/volume1/docker/voe-dl/`.
2. In **Container Manager**, either:
   - **Project → Create**: use this repository's `docker-compose.yml` and
     adjust the volume paths to the folders above, or
   - **Registry**: download `ghcr.io/p4ul17/voe-dl:latest` and create a
     container with port `8080` and the two volume mounts `/downloads` and
     `/data`.
3. Open `http://<nas-ip>:8080` and paste your voe.sx links.

### Configuration

| Variable | Default | Description |
|---|---|---|
| `VOE_DL_HOST` | `0.0.0.0` | Listen address |
| `VOE_DL_PORT` | `8080` | Listen port |
| `VOE_DL_OUTPUT_DIR` | `/downloads` | Folder for finished videos |
| `VOE_DL_DATA_DIR` | `/data` | Folder for the persistent queue (`queue.json`) |
| `VOE_DL_TEMP_DIR` | `/data/tmp` | Folder for incomplete `.part`/`.ytdl`/fragment files |
| `VOE_DL_MAX_CONCURRENT` | `1` | Number of simultaneous downloads |
| `VOE_DL_PROXY` | – | Optional HTTP/HTTPS proxy URL |
| `VOE_DL_AUTH_USER` | `admin` | Basic auth username (used when a password is set) |
| `VOE_DL_AUTH_PASSWORD` | – | Set to enable HTTP basic auth for the web UI |
| `VOE_DL_LOG_REQUESTS` | `0` | Set to `1` to log HTTP requests |

Run the server without Docker via `uv run voe-dl-web` (or `voe-dl-web` after
`pip install .`); see `voe-dl-web --help` for `--output-dir`, `--data-dir`,
`--port`, `--max-concurrent`, `--auth-user` and `--auth-password`.

---

## 🛠 Common Errors & Fixes

### ❌ SyntaxError when pasting into Python
Make sure you run commands in **CMD/Terminal**, not in the Python shell (`>>>` prompt).

### ❌ CMD window closes instantly
Open CMD manually and run the tool from there to see error output.

### ❌ `requests.exceptions.InvalidSchema`
Make sure the URL is valid and doesn't contain brackets or formatting issues.

✅ Correct:
```
https://voe.sx/fi3fqtyh7932
```

### ❌ No connection adapter found
Ensure the URL starts with `http://` or `https://` and doesn't contain strange characters.

---

## 🆘 Help
Run:
```bash
voe-dl -h
```
This will print all available options:

```
-h, --help              Show help message and exit
-u, --url               Download single video from URL
-l, --list              Download videos from a text file (one URL per line)
-w, --workers           Number of parallel download threads (default: 4)
--name                  Custom filename for downloaded videos
--numbering             Enable episode numbering (S##E## format)
--dry-run               Test download process without actually downloading
--temp-dir              Store incomplete .part/.ytdl files in this directory
--no-pipe               Download normally even when stdout is piped
```

---

## 💡 Contributing

Pull requests are welcome! If you fix a bug or add a feature, please update the README accordingly.

