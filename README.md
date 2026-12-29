aw-watcher-spotify
==================

Watches your currently playing Spotify track. This is on a per-user basis since it uses the Spotify Web API, so you don't need to run it on all your machines if you don't want the redundancy.

This watcher is currently in a early stage of development, please submit PRs if you find bugs!


## Usage

### Step 0: Create Spotify Web API token

Go to [Spotify Developer Dashboard](https://developer.spotify.com/dashboard/applications) and create a new application.

In the app settings, add `http://127.0.0.1:8088` in the Redirect URIs section.

### Step 1: Install

With [pipx](https://pipx.pypa.io/stable/installation/) (needs git):

```sh
pipx install git+https://github.com/ActivityWatch/aw-watcher-spotify
```

If pipx says that its folder is not on your `PATH`, run `pipx ensurepath`, then log out and in again.

### Step 2: Enter credentials

Run it once in a terminal:

```sh
aw-watcher-spotify
```

The first time it only creates its config file and tells you where it is. Open that file, fill in the three values
and remove the `#` in front of them:

```toml
[aw-watcher-spotify]
username = "your_spotify_username"
client_id = "your_client_id_here"
client_secret = "your_client_secret_here"
```

Run `aw-watcher-spotify` again. Your browser opens once, so that you can log in to Spotify.
Play a song on any of your devices (not in offline mode): its name appears in the terminal.
Stop the watcher with Ctrl+C.

### Step 3: Let ActivityWatch start it

1. Restart ActivityWatch, so that it finds the new watcher.
2. Click its tray icon and choose **Modules → aw-watcher-spotify**.

That's all: it needs no terminal any more, and it starts together with ActivityWatch from now on.

Not in the menu? Then ActivityWatch doesn't see the folder pipx installs to (`pipx environment` shows it as
`PIPX_BIN_DIR`). Log out and in again after `pipx ensurepath`.

ActivityWatch says that the watcher crashed, although it works in a terminal? The Tauri app of ActivityWatch up to v0.14.6
looks for the config file in another folder. Copy the folder `aw-watcher-spotify` from step 2 there, then restart
ActivityWatch; it asks you to log in to Spotify once more:

- Windows: `%LOCALAPPDATA%\activitywatch-default\activitywatch-default\`
- macOS: `~/Library/Application Support/activitywatch-default/`
- Linux: `~/.config/activitywatch-default/`

### Running from source

With [poetry](https://python-poetry.org/), in a clone of this repository:

```sh
poetry install
poetry run aw-watcher-spotify
```


## Viewing listening history

In ActivityWatch, open **Raw Data** and look for a populated
`aw-watcher-spotify_<hostname>` bucket. Use the full bucket ID, including the
hostname of the machine **running this watcher**, even if Spotify is playing on
another device. Select a date or time range when the watcher recorded playback.

### Top artists, tracks, or albums

In web UIs with **Top Bucket Data** (verified in desktop **v0.14.0b8**; not
available in **v0.13.2**):

1. Open **Activity**, select the watcher host and a date with listening data.
2. Choose **Edit view → Add visualization**.
3. Open the new card's gear menu and select **Top Bucket Data**.
4. Choose the full Spotify bucket ID under **Bucket**, then `artist`, `title`,
   or `album` under **Field in event data**.
5. Click **Save** to keep the card and its selections across reloads.

The totals are **recorded listening duration**, not play counts. Grouping by
`title` can combine different tracks with the same title.

### Older web UIs

On desktop **v0.13.2**, use **Timeline** to see recorded tracks chronologically,
or choose **Open** next to the Spotify bucket under **Raw Data** to inspect its
timeline and event fields. Set **Show from** and **to** to the relevant dates,
then click **Apply**. These paths do not require upgrading to a beta release.

**Custom Visualization** loads a separately served HTML page; it does not select
a data bucket. This watcher does not provide such a page, so entering
`aw-watcher-spotify` there cannot display its listening history.


## Note

Even without using this watcher, you can get a full export of the last year of listening history by requesting an export directly from Spotify here: https://www.spotify.com/us/account/privacy/

The export contains, among other things:

- **Streaming history for the past year**
- Playlists
- Search queries
- A list of items saved in your library
- User data
- Inferences

(thanks [@oreHGA](https://github.com/oreHGA) for the tip!)
