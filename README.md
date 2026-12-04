# Request-Queue

A request queue with a page a browser source can show. Requests arrive over plain HTTP and
the page renders one entry at a time; the source is transparent when the queue is empty.

## Installation

1. Double-click `start-with-update.bat` and leave the window open — it installs the newest
   published release first, then starts. `start-resolver.bat` starts whatever is already
   there. The first run creates a private `.venv` and installs the downloader; later runs
   refresh it, and the banner says whether `ffmpeg` was found.
2. OBS -> **Sources -> + -> Browser**
   - URL `http://127.0.0.1:8765/player.html`
   - 1920 x 1080, **Shutdown source when not visible** off,
     **Refresh browser when scene becomes active** off
3. OBS -> **View -> Docks -> Custom Browser Docks...** -> name `Request-Queue`,
   URL `http://127.0.0.1:8765/dock`

Needs Windows, Python 3.10+ (or `uv`) and OBS. Nothing is installed system-wide.
If entries will not load or play, run `doctor.bat` and read the last block.

## Example invocations

Queue an entry (plain GET, so curl, a browser tab or a bot action all work):

    http://127.0.0.1:8765/api/queue?v=<id>&by=<name>

One HTTP Request action, method GET, in Streamer.bot:

    http://127.0.0.1:8765/api/queue?v=%message%&by=%user%

    /api/queue                     what is current and what is waiting (JSON)
    /api/queue/dismiss             drop the current entry, promote the next
    /api/queue/remove?v=<id>       drop one waiting entry
    /api/queue/clear               empty the queue
    /api/autoplay?on=1             hand over to the next entry automatically
    /api/play  /api/pause  /api/toggle  /api/restart
    /api/state                     what the source is doing
