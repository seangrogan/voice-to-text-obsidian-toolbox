# voice-to-text-obsidian-toolbox

I have started using my Samsung's phone's voice recorder while I'm out for walks. Think like Star Trek's Captian's Log. I wanted to transcribe my notes to text and automatically add them to my Obsidian notebook.

So I compiled a few Python scripts to do it. They move notes to my obsidian folder, transcribe them with Whisper, and write a Markdown note
into my vault. Everything runs on my own computer. 

## How it works

My phone uploads new recordings to my Nextcloud server, and the Nextcloud desktop client syncs them down to my computer. From there, a scheduled task runs the pipeline:

```
Phone voice recorder
   │  
   ▼
Nextcloud auto-upload, then desktop sync
   │  
   ▼
Sync folder on my computer          ← src
   │  
   ▼
move_audio_logs.py
   │  
   ▼
Audio folder in the vault           ← audio_dir
   │  
   ▼
voice_to_text_converter.py  	    transcribes it locally with Whisper
   │  
   ▼
Notes folder in the vault           ← notes_dir
   │  
   ▼
archive_audio_logs.py               moves audio older than a month to my NAS
   │  
   ▼
Archive folder on the NAS           ← archive_dir
```

I set up a windows Task Scheduler event to run `obsidian_vtt.py` which runs those steps in order

Nextcloud is how the files get to my computer. Syncthing, Dropbox, OneDrive, or plugging your phone in would all work the same, as long as the recordings end up in a `src` folder.

## The scripts

- **`move_audio_logs.py`** moves recordings from the sync folder into the vault. It waits until a file's size stops changing so it doesn't grab one that's half-synced. Note that it *moves* the files, it doesn't copy them.
- **`voice_to_text_converter.py`** transcribes each recording into a note with some frontmatter (date recorded, length, which Whisper model was used) and an embed of the audio. The note remembers which audio file it came from, so you can rename it to whatever you want. If I later switch to a bigger Whisper model, it redoes the notes that were made with a smaller one.
- **`archive_audio_logs.py`** is used to move old audio files out of my Obsidian vault. After a set number of days (30) it copies the audio to an archive folder (mine is on a NAS), checks the copy, updates the note to link to the archived file, and then deletes the original. If the NAS isn't reachable it does nothing and tries again next run.
- **`obsidian_vtt.py`** runs all of the above in order.

## Setup

```bash
pip install -r requirements.txt
cp default_params.example.json default_params.json
```

## Configuration

Your folders and settings go in `default_params.json`, or you can use command line arguments,

| Key            | Command line                                   | What it does                                                        |
|----------------|------------------------------------------------|---------------------------------------------------------------------|
| `src`          | `--src`                                        | Where new recordings show up (e.g. your Nextcloud folder)           |
| `audio_dir`    | `--audio-dir`                                  | The folder in your vault the audio gets moved into                  |
| `notes_dir`    | `--notes-dir`                                  | The folder in your vault the notes get written to                   |
| `archive_dir`  | `--archive-dir`                                | Where old audio gets archived. Set it to `null` to skip archiving   |
| `settle`       | `--settle`                                     | Seconds a file has to sit unchanged before it's moved (default 10)  |
| `ext`          | `--ext` (`move_audio_logs.py` only)            | Which audio file types to pick up                                   |
| `model`        | `-m`, `--model`                                | Whisper model: tiny, base, small, medium, turbo or large (default turbo) |
| `language`     | `-l`, `--language`                             | Language code like `"en"`, or `null` to let Whisper figure it out   |
| `time_limit`   | `-t`, `--time-limit`                           | Stop starting new transcriptions after this many minutes, or `null` |
| `archive_days` | `--archive-days` (`-d`, `--days` in `archive_audio_logs.py`) | How old a recording has to be before it's archived (default 30)     |
| `nas_timeout`  | `--nas-timeout` (`archive_audio_logs.py` only) | How long to wait for the archive folder before giving up (default 15 seconds) |
| `no_checksum`  | `--no-checksum` (`archive_audio_logs.py` only) | Set to `true` to check archived copies by size only, which is faster |


## Running it

```bash
# Everything from default_params.json
python obsidian_vtt.py

# Change something for one run
python obsidian_vtt.py --model small --time-limit 90
```

Each script should be able to run on its own, and they all take `--help`. The converter and archiver have a `--dry-run` option, which is worth using the first time.

The recording date comes from the filename. My recorder names files like `Voice_241031_142530.m4a` (`yyMMdd_HHmmss`). If yours doesn't, transcription still works, but the note won't have a recorded date and the archiver will leave that file alone.

## Privacy

These are personal recordings, so I wanted to be careful with them:

- Transcription happens locally. The only time anything goes over the network is Whisper's one-time model download, plus your own NAS if you use the archive step.
- The logs (in `logs/` next to the scripts) list filenames and paths, but never what you said.
- The `.gitignore` keeps audio files, logs, and your `default_params.json` out of git. Keep your vault outside this folder anyway.
