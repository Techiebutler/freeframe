"""What ffmpeg and ffprobe may open while they read an uploaded file.

An upload's bytes are the uploader's, and ffmpeg picks a demuxer from those
bytes (and from the name it is given), not from the type the client declared.
Some demuxers do not stop at the input: `hls` and `dash` fetch every segment and
key URL their playlist names, from any host; `concat`, `imf`, `sdp` and
`ffmetadata` open further inputs as well. An editor who uploads an HLS playlist
named `*.m3u8` made the worker fetch arbitrary internal URLs and read the media
back through the probe.

So every ffmpeg or ffprobe that reads an upload gets both lists below, as input
options (before its `-i`):

- `-format_whitelist`: ffmpeg still probes the bytes, and refuses the input in
  avformat_open_input, before the demuxer reads its header, when the demuxer it
  picked is not listed. The playlist demuxers are not listed, so they never
  open anything. This is the list that closes the hole; the protocol list alone
  would not, because the playlist and its segments are both plain http.
- `-protocol_whitelist`: the input's own scheme and what it is layered on.
  Defence in depth, and it is inherited by anything the demuxer opens.

The demuxers are the ones ffmpeg 7.1 picks for the formats the upload allowlist
(apps/api/schemas/upload.py ALLOWED_MIME_TYPES) admits, measured on the release
image. A name matches ffmpeg's whole comma list, so `mov` admits
`mov,mp4,m4a,3gp,3g2,mj2` and `matroska` admits `matroska,webm`. A container
added to the upload allowlist has to be added here, or its uploads fail to
probe.

Never apply these to an input the pipeline wrote itself, like the HLS ladder
`_build_download_mp4` reads back: that one is an `hls` playlist on purpose.
"""

UPLOAD_DEMUXERS = (
    # Video and audio containers
    "mov",          # mp4, m4v, mov, m4a, 3gp, heic
    "matroska",     # mkv, webm
    "avi",
    "asf",          # wmv
    "mpeg",         # mpg program stream
    "mpegts",       # transport stream bytes, which .mpg and camera files carry
    "mpegvideo",    # raw MPEG-1/2 video (m2v)
    "mp3",
    "aac",          # ADTS
    "ogg",          # ogg, oga, ogv, opus
    "flac",
    "wav",          # wav, bwf, rf64
    "aiff",
    # Still images. image2 picks by file name: process_image names its temp
    # file `.img`, an image2 extension, so every JPEG is read through it (the
    # other formats out-score it by content), and the watermark task keeps the
    # upload's extension, so a `.jpg` goes the same way. image2 opens only the
    # name it is given unless the name carries a `%d` sequence pattern, and
    # none can: the stem is always the worker's own (`tmpXXXX`, `source`), the
    # extension is one dot-free component, and a presigned URL's query string
    # keeps image2 from claiming the URL at all (measured: a remote .jpg
    # probes as jpeg_pipe).
    "image2",
    "jpeg_pipe",
    "png_pipe",
    "apng",
    "webp_pipe",
    "tiff_pipe",
    "gif",
)

_FORMATS = ",".join(UPLOAD_DEMUXERS)

# A presigned GET: http or https, and what those are built on. `httpproxy` is
# the CONNECT tunnel ffmpeg opens for https when the operator sets http_proxy;
# without it every https read fails behind an egress proxy. The proxy host
# comes from the worker's environment, never from the upload.
REMOTE_PROTOCOLS = "http,https,tcp,tls,httpproxy"
# A temp file the worker downloaded the upload to.
LOCAL_PROTOCOLS = "file"


def upload_input_args(*, local: bool = False) -> list[str]:
    """Input options for an ffmpeg or ffprobe reading an uploaded file.

    `local` is for a path on the worker's disk, otherwise the input is a
    presigned URL. Place the result immediately before `-i` (ffmpeg) or before
    the input (ffprobe); after the input, ffmpeg reads them as output options
    and ignores them for the input.
    """
    return [
        "-protocol_whitelist", LOCAL_PROTOCOLS if local else REMOTE_PROTOCOLS,
        "-format_whitelist", _FORMATS,
    ]
