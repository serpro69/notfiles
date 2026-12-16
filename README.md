[![Stand With Ukraine](https://raw.githubusercontent.com/vshymanskyy/StandWithUkraine/main/banner2-direct.svg)](https://stand-with-ukraine.pp.ua)

# rebel-config

These are not the <s>droids</s> .files you're looking for

> These are my dotfiles. There are many like them, but these ones are mine.
>
> My dotfiles are my tools. I must master and configure my dotfiles as I must master my own life.
> My dotfiles, without me, are useless. Without my dotfiles, I am useless. I must make my dotfiles work as I make my life work.
>
> I will master the secrets of my dotfiles. I will keep my dotfiles clean and organized as I keep my thoughts organized. We will become one with each other.
>
> Before the eyes of the command line gods, this creed I swear: my dotfile and I are the warriors of workflows, the masters of systems, the defenders of productivity. So be it, until victory is mine and there is no need for more configuration.
>
> This is the way (...to describe your dotfiles)

## Prerequisites

- `git`

- `zsh`
    - install `zsh` (e.g. `sudo apt-get install zsh`)
    - set `zsh` as default shell: `chsh -s $(which zsh)`
        - restart user session to apply the change
        - _NB! `chsh` does not work on every system_

- cli tools:
    - [`fzf`](https://github.com/junegunn/fzf)

        ```bash
        # linux
        git clone --depth 1 https://github.com/junegunn/fzf.git ~/.fzf
        ~/.fzf/install --xdg
        # mac
        brew intall fzf
        ```

    - [`bat`](https://github.com/sharkdp/bat)

    - [`delta`](https://github.com/dandavison/delta)

    - [`eza`](https://github.com/eza-community/eza)

    - [`fd`](https://github.com/sharkdp/fd)

    - [`ripgrep`](https://github.com/BurntSushi/ripgrep)

    - [`sd`](https://github.com/chmln/sd)

- optional tools/apps:
    - [alacritty](https://github.com/alacritty/alacritty)

## Installation

1. Download or clone the repository

```shell
git clone --recurse-submodules git@github.com:serpro69/dotfiles.git ~/dotfiles

cd ~/dotfiles

make configure
```

2. Run the init script

```shell
cd ~/dotfiles
./init.zsh
```

or:

```bash
make init
```

3. Restart the shell (or run `exec zsh`)

## Post-install

### MacOS

- Update iterm2 settings
    - Preferences -> General -> Settings -> Load preferences from a custom folder or URL
        - Set the path to `~/dotfiles/config/iterm2`
        - Enable "Save changes: When Quitting"
    - Restart iterm2

- Update keyboard shortcuts
    - Preferences -> Keyboard -> Keyboard Shortcuts -> Input Sources
        - Disable "Select the previous input source"
          (it's mapped to `^space` which is used in a lot of other places, e.g. vim)

#### WhisperX file transcription on Apple Silicon

`wxf` transcribes recordings locally in their original language. It uses multilingual
`large-v3` on Metal (FP16) with a CPU (FP32) fallback. Word alignment runs on
CPU. Community-1 uses Metal when PyTorch supports it. If speaker identification
fails on Metal, `wxf` retries that stage on CPU and keeps it on CPU for the rest
of the batch. Transcription keeps its own device setting. The live `wlk-nb`
setup stays separate.

Install `uv` and `ffmpeg`, accept the [Community-1 model conditions](https://huggingface.co/pyannote/speaker-diarization-community-1)
and [create a fine-grained token with read access to that model](https://huggingface.co/settings/tokens/new?tokenType=fineGrained&displayName=wxf&repos=model%3Apyannote%2Fspeaker-diarization-community-1&repoPermissions=repo.content.read).
Check that Community-1 is selected before creating the token. An exported `HF_TOKEN` takes
precedence over a saved login. Omit the login step if that variable is already set.

```zsh
uv venv --python 3.12 ~/.venvs/whisperx
uv pip install --python ~/.venvs/whisperx/bin/python 'whisperx==3.8.6' 'ctranslate2==4.9.3'
~/.venvs/whisperx/bin/hf auth login
exec zsh
```

```zsh
wxf meeting.m4a
wxf meeting.m4a --language no --speakers 3 --json --force
wxf ~/Recordings/*.m4a --min-speakers 2 --max-speakers 5
```

Language and speaker count default to automatic detection per file. Use
`--language en` or `--language no` if the opening 30 seconds are misleading.
Word alignment requires a supported language. First use downloads several GB
of model weights. The speaker model loads before transcription to catch access
problems early.

Each uncached stage reports its own percentage and elapsed time on stderr.
Updates appear when WhisperX reports a new 10% interval, reaches 99%, or sends
an update after 30 seconds. Speaker identification divides the scale between
segmentation and speaker embeddings. The two parts can take very different
amounts of time. Final speaker clustering can take a while at 99%.

Each recording gets a UTF-8 `<stem>.diarized.txt` beside it. `--json` also
writes `<stem>.diarized.json` with word timings and speakers. If any requested
output exists, the whole recording is skipped unless you pass `--force`.
Use different stems for recordings in the same directory. Files run sequentially.
A bad file leaves later files in the queue. Shared setup failures stop the batch.
Any failure produces a nonzero exit status.

Transcripts, aligned words and speaker results persist as **plain text JSON** under
`${XDG_CACHE_HOME:-$HOME/.cache}/whisperx/`. Removing an export leaves these
copies in place. Identical audio files with the same language setting share a
cache. Changing the speaker count reuses alignment. `--force` replaces requested
exports and still uses the cache. Remove the corresponding cache directory to
recompute all stages.

Run the offline tests from the repository root with
`~/.venvs/whisperx/bin/python -B -m unittest discover -s test -p 'test_whisperx_file.py'`.

For a live check, the account owner must first resolve any Community-1 HTTP 401
by checking the token and model access. The offline tests simulate speaker turns.
Run `wxf interview.m4a --speakers 2 --json` on a known two-person recording and
check the speaker changes against the audio and the JSON word labels.
