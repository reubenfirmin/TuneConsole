#!/usr/bin/env bash
# Prepare the audio tools embedded in the native app.
set -euo pipefail
cd "$(dirname "$0")"

# Shared with yt-playlist.spec so version bumps cannot drift.
source ./audio-versions.env
ffmpeg_source="ffmpeg-$ffmpeg_version.tar.xz"
chromaprint_source="chromaprint-$chromaprint_version.tar.gz"
fpcalc_archive="chromaprint-fpcalc-$chromaprint_version-macos-universal.tar.gz"
chromaprint_url="https://github.com/acoustid/chromaprint/releases/download/v$chromaprint_version"

mkdir -p .audio
cd .audio

download() {
  local filename=$1 url=$2 sha256=$3
  if [[ ! -f "$filename" ]]; then
    curl --fail --location --connect-timeout 15 --max-time 90 --retry 2 \
      --silent --show-error --output "$filename.download" "$url"
    printf '%s  %s\n' "$sha256" "$filename.download" | shasum -a 256 --check
    mv "$filename.download" "$filename"
  fi
  printf '%s  %s\n' "$sha256" "$filename" | shasum -a 256 --check
}

# The FFmpeg pin was verified with the upstream release-signing key.
download "$ffmpeg_source" "https://ffmpeg.org/releases/$ffmpeg_source" \
  de668509caf9e35e3cd162473441fdb29538c6d96ed080292b3cf9e6fc5d558f
download "$chromaprint_source" "$chromaprint_url/$chromaprint_source" \
  9d33482e56a1389a37a0d6742c376139fa43e3b8a63d29003222b93db2cb40da
download "$fpcalc_archive" "$chromaprint_url/$fpcalc_archive" \
  31f654cce8308fcb22869d043770eb66afffed95e8a548fd877f0e670c16d7ec

if [[ ! -x fpcalc ]]; then
  tar -xzf "$fpcalc_archive" --strip-components 1
fi
if [[ ! -f "chromaprint-$chromaprint_version/LICENSE.md" ]]; then
  tar -xzf "$chromaprint_source" "chromaprint-$chromaprint_version/LICENSE.md"
fi
if [[ ! -x "ffmpeg-$ffmpeg_version/ffmpeg" || ! -x "ffmpeg-$ffmpeg_version/ffprobe" || ! -f "ffmpeg-$ffmpeg_version/COPYING.LGPLv2.1" ]]; then
  rm -rf "ffmpeg-$ffmpeg_version"
  tar -xJf "$ffmpeg_source"
  (
    cd "ffmpeg-$ffmpeg_version"
    export MACOSX_DEPLOYMENT_TARGET=11.0
    ./configure --disable-autodetect --disable-debug --disable-doc --disable-network \
      --disable-ffplay --disable-avdevice --disable-x86asm --disable-everything --enable-zlib \
      --enable-protocol=file,pipe \
      --enable-demuxer=aac,flac,matroska,mov,mp3,ogg,wav \
      --enable-decoder=aac,alac,flac,mjpeg,mp3,opus,pcm_*,png,vorbis \
      --enable-parser=aac,flac,mpegaudio,opus,vorbis \
      --enable-encoder=mjpeg,pcm_f64le,pcm_s16le \
      --enable-filter=aformat,anull,aresample,format,null,scale \
      --enable-muxer=hash,image2pipe,pcm_s16le
    make -s -j "$(sysctl -n hw.logicalcpu)" ffmpeg ffprobe
  )
fi
