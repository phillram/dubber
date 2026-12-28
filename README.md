# Dubber

Puts sound with a picture or a video. Pick a picture, add a pile of sound
files, hit **Make videos**: you get one video per sound file, each exactly as
long as its sound. Made for turning phone voicemails into videos you can keep
and share, and it comes with a voicemail picture for that.

![Dubber](docs/main.png)

Everything is as lossless as the format allows. Sound is copied as it is
whenever it fits, and otherwise re-encoded without loss. A video's picture is
never re-encoded.

Windows only. Nothing goes online.

## Get it

Download `Dubber.exe` from the
[latest release](https://github.com/phillram/dubber/releases/latest) and run
it. Nothing else to install. You can also drop files onto the exe: pictures
become the picture, everything else is added as sound.

Or from source (Python 3.10+):

```
pip install -r requirements.txt
python -m dubber
```

## Using it

1. **Choose…** a picture or a video, or drop one on the top panel.
   **Voicemail picture** uses the built-in one.
2. **Add files…** or **Add folder…**, or drop them on the list. A folder brings
   in every sound file inside it, subfolders included.
3. Pick where to save: next to each sound file, or all in one folder.
4. Hit **Make videos**.

Each video is named after its sound file (`message.amr` → `message.mp4`).
Nothing is overwritten: if that name is taken you get `message (2).mp4`.

Hitting **Make videos** again makes only what's new or failed. Once everything
on the list is done, it makes them all again. Double-click a finished row to
play it; click a row to read its whole status under the progress bar.

### With a picture

The picture shows for the whole sound, at its own size. **Very high quality**
looks the same as the original and plays everywhere. **Lossless (4:4:4)** keeps
every pixel, but some phones and TVs can't play it. **Size** can shrink a huge
picture (a phone photo, say) to fit 4K or 1080p. Pictures are never enlarged.

Even an hour of sound takes only a few seconds.

### With a video

The video is copied as it is. If it's shorter than the sound it loops; if it's
longer it stops where the sound does. Its own sound is replaced.

### Sound

The sound is copied bit for bit when the format can hold it. When it can't, it
is re-encoded: **Lossless** (ALAC in MP4, FLAC in MKV) plays exactly what the
original plays, and **AAC** is smaller, at a slight loss. That covers AMR
voicemails, WAV, and 8 kHz MP3 voicemails, which MP4 doesn't allow.

### MP4 or MKV

MP4 plays everywhere. MKV holds anything as it is. A video whose picture MP4
can't hold is saved as MKV, and its status says so.

### The voicemail picture

It's [assets/voicemail.png](assets/voicemail.png) (1920×1080), if you want it
for anything else.

## Building

```
pip install -r requirements.txt pyinstaller pytest numpy
python -m pytest tests
python tools/build_exe.py
```

`tools/make_icon.py` and `tools/make_voicemail_image.py` redraw the icon and
the voicemail picture.
