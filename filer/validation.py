import io
import typing

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _


User = get_user_model()  # Needed for typing


class FileValidationError(ValidationError):
    pass


def deny(file_name: str, file: typing.IO, owner: User, mime_type: str) -> None:
    file_type = file_name.rsplit(".")[-1]
    if file_type == file_name:
        raise FileValidationError(
            _('File "{file_name}": Upload denied by site security policy').format(file_name=file_name)
        )
    raise FileValidationError(
        _('File "{file_name}": {file_type} upload denied by site security policy').format(
            file_name=file_name,
            file_type=file_type.upper()
        )
    )


def deny_html(file_name: str, file: typing.IO, owner: User, mime_type: str) -> None:
    """Simple validator that denies all files. Separate for HTML since .html and .htm are both
    common suffixes for text/html files."""
    raise FileValidationError(
        _('File "{file_name}": HTML upload denied by site security policy').format(file_name=file_name)
    )


TRIGGER_XSS_THREAD = (
    # Part 1: Event attributes that take js code as values
    # See https://developer.mozilla.org/en-US/docs/Web/SVG/Attribute/Events
    "onbegin=", "onend=", "onrepeat=",
    "onabort=", "onerror=", "onresize=", "onscroll=", "onunload=",
    "oncopy=", "oncut=", "onpaste=",
    "oncancel=", "oncanplay=", "oncanplaythrough=", "onchange=", "onclick=", "onclose=", "oncuechange=", "ondblclick=",
    "ondrag=", "ondragend=", "ondragenter=", "ondragleave=", "ondragover=", "ondragstart=", "ondrop=",
    "ondurationchange=", "onemptied=", "onended=", "onerror=", "onfocus=", "oninput=", "oninvalid=",
    "onkeydown=", "onkeypress=", "onkeyup=", "onload=", "onloadeddata=", "onloadedmetadata=", "onloadstart=",
    "onmousedown=", "onmouseenter=", "onmouseleave=", "onmousemove=", "onmouseout=", "onmouseover=", "onmouseup=",
    "onmousewheel=", "onpause=", "onplay=", "onplaying=", "onprogress=", "onratechange=", "onreset=", "onresize=",
    "onscroll=", "onseeked=", "onseeking=", "onselect=", "onshow=", "onstalled=", "onsubmit=", "onsuspend=",
    "ontimeupdate=", "ontoggle=", "onvolumechange=", "onwaiting=",
    "onactivate=", "onfocusin=", "onfocusout=",
) + (
    # Part 2:
    # Reject base64 obfuscated content
    ";base64,",
) + (
    # Part 3: Obvious scripts
    # Reject direct <scrpit> tags or javascript: uri
    "<script",
    "javascript:",
)


def validate_svg(file_name: str, file: typing.IO, owner: User, mime_type: str) -> None:
    """SVG files must not contain script tags or javascript hrefs.
    This might be too strict but avoids parsing the xml"""

    from html import unescape

    content = unescape(file.read().decode('utf-8').lower())
    if any(map(lambda x: x in content, TRIGGER_XSS_THREAD)):
        import warnings

        warnings.warn(
            "SVG validation via string matching is deprecated and will be removed. "
            "SVGs will be sanitized instead. Remove this message by removing "
            "{\"image/svg+xml\": [\"filer.validation.sanitize_svg\"]} from your "
            "FILER_ADD_FILE_VALIDATORS settings",
            DeprecationWarning,
            stacklevel=2,
        )
        # If any element of TRIGGER_XSS_THREAD is found in file, raise FileValidationError
        raise FileValidationError(
            _('File "{file_name}": Rejected due to potential cross site scripting vulnerability')
            .format(file_name=file_name)
        )


# Raster formats that may stay embedded in an SVG as ``data:`` URLs (Figma and
# other design tools export bitmaps this way). py-svg-hush drops every ``data:``
# URL that is not listed here, so nested SVG and HTML documents stay removed.
SVG_KEEP_DATA_URL_MIME_TYPES = {"image": ["png", "jpeg", "jpg", "gif", "webp"]}


def sanitize_svg(file_name: str, file: typing.IO, owner: User, mime_type: str) -> None:
    from py_svg_hush import filter_svg

    content = file.read()
    try:
        if getattr(settings, "FILER_SVG_ALLOW_EMBEDDED_IMAGES", False):
            sanitized = filter_svg(content, keep_data_url_mime_types=SVG_KEEP_DATA_URL_MIME_TYPES)
        else:
            sanitized = filter_svg(content)
    except ValueError:
        sanitized = None

    if sanitized is None:
        raise FileValidationError(
            _('File "{file_name}": Rejected due to incompatible format')
            .format(file_name=file_name)
        )

    file.seek(0)  # Rewind file
    file.truncate()  # Delete old content
    file.write(sanitized)  # write to binary file with utf-8 encoding


# ``Image.info`` keys that carry potentially sensitive metadata. Pillow only
# writes these back when they are explicitly passed to ``save()``, so a plain
# re-save drops them. We re-encode whenever any of them (or EXIF, or PNG text
# chunks) is present. The ICC color profile is intentionally *not* listed here:
# it is not sensitive and is preserved on re-save to keep colors intact.
STRIPPABLE_METADATA_KEYS = (
    "exif",
    "xmp",
    "XML:com.adobe.xmp",
    "iptc",
    "photoshop",
    "comment",
)


def _is_lossless_webp(file: typing.IO) -> bool:
    """Tell whether all image data of a WebP file is lossless (``VP8L``): Pillow
    does not report it. Animation frames (``ANMF``) hold their image data in
    sub-chunks after a 16 byte header."""
    import struct

    position = file.tell()
    lossless = False
    try:
        file.seek(12)  # Skip RIFF header and form type
        while header := file.read(8):
            fourcc, size = struct.unpack("<4sI", header)
            if fourcc == b"ANMF":
                frame = file.read(24)
                fourcc = frame[16:20]
                file.seek(size - len(frame) + (size & 1), 1)
            else:
                file.seek(size + (size & 1), 1)
            if fourcc in (b"VP8 ", b"ALPH"):  # Lossy image data
                return False
            lossless = lossless or fourcc == b"VP8L"
    except (OSError, struct.error):
        return False
    finally:
        file.seek(position)
    return lossless


def strip_exif(file_name: str, file: typing.IO, owner: User, mime_type: str) -> None:
    """Remove EXIF and other metadata (XMP, IPTC, PNG text chunks, ...) from an
    uploaded image by re-encoding it with Pillow. Pillow only writes such
    metadata when explicitly passed to ``save()``, so a plain re-save drops it.
    The ICC color profile is preserved so colors are not altered. Images with
    detected C2PA Content Credentials are left byte for byte unchanged unless
    ``FILER_STRIP_EXIF_KEEP_C2PA`` is ``False``. This also retains all their other
    metadata. Credential signatures are not verified.

    The IPTC digital source type, which e.g. marks images created using
    generative AI, is written back in a minimal XMP packet unless
    ``FILER_STRIP_EXIF_KEEP_DIGITAL_SOURCE_TYPE`` is set to ``False``. Embedded
    C2PA Content Credentials are removed when preservation is disabled because
    re-encoding can invalidate their binding to the file. If the image has no
    XMP digital source type, the one stated in its Content Credentials is
    written instead."""
    from PIL import Image, UnidentifiedImageError

    from . import settings as filer_settings
    from .utils.provenance import (
        build_xmp_packet,
        detect_digital_source_type,
        embed_xmp,
        get_c2pa_digital_source_type,
        read_content_credentials,
        read_xmp_packet,
        xmp_save_options,
    )

    content_credentials = read_content_credentials(file)
    file.seek(0)
    try:
        image = Image.open(file)
    except (UnidentifiedImageError, OSError):
        raise FileValidationError(
            _('File "{file_name}": Rejected due to incompatible format')
            .format(file_name=file_name)
        )

    if content_credentials is not None and filer_settings.FILER_STRIP_EXIF_KEEP_C2PA:
        # Re-encoding or removing metadata can invalidate the signed binding.
        # Preserve every byte, including EXIF, without asserting validity.
        file.seek(0)
        return

    has_metadata = (
        bool(image.getexif())
        or any(image.info.get(key) for key in STRIPPABLE_METADATA_KEYS)
        or bool(getattr(image, "text", None))  # PNG tEXt/iTXt/zTXt chunks
        # JPEG APP segments, e.g. XMP (which Pillow < 11 does not add to
        # ``info``), IPTC or C2PA. Pillow writes JFIF, ICC and Adobe segments itself.
        or any(
            marker not in ("APP0", "APP2", "APP14")
            or (marker == "APP2" and not content.startswith(b"ICC_PROFILE"))
            for marker, content in getattr(image, "applist", ())
        )
        or content_credentials is not None
        # XMP Pillow does not expose: GIF, or PNG after the image data
        or bool(read_xmp_packet(file))
    )
    if not has_metadata:
        file.seek(0)
        return

    image_format = image.format
    save_kwargs = {"format": image_format}
    icc_profile = image.info.get("icc_profile")
    if icc_profile:
        save_kwargs["icc_profile"] = icc_profile
    if image_format == "JPEG":
        save_kwargs["quality"] = "keep"
        if image.info.get("progression"):
            save_kwargs["progressive"] = True
        save_kwargs["optimize"] = True
    elif image_format == "WEBP":
        save_kwargs["lossless"] = _is_lossless_webp(file)
        save_kwargs["quality"] = image.info.get("quality", 80)
        if image.info.get("method") is not None:
            save_kwargs["method"] = image.info["method"]
    elif image_format == "GIF":
        # Pillow writes the comment back unless told otherwise
        save_kwargs["comment"] = b""

    xmp = None
    if filer_settings.FILER_STRIP_EXIF_KEEP_DIGITAL_SOURCE_TYPE:
        # Without XMP, the removed Content Credentials may state it
        digital_source_type = (
            detect_digital_source_type(image, file)
            or get_c2pa_digital_source_type(content_credentials)
        )
        if digital_source_type:
            xmp = build_xmp_packet(digital_source_type)
            save_kwargs.update(xmp_save_options(image_format, xmp))

    try:
        if getattr(image, "is_animated", False):
            # Keep all frames with their timing: a plain save only writes the first
            durations, disposals = [], []
            for frame in range(image.n_frames):
                image.seek(frame)
                image.load()
                durations.append(image.info.get("duration", 0))
                disposals.append(getattr(image, "disposal_method", 0))
            image.seek(0)
            save_kwargs.update(save_all=True, duration=durations)
            if "loop" in image.info:  # A GIF without loop plays once
                save_kwargs["loop"] = image.info["loop"]
            if image_format == "GIF":
                save_kwargs["disposal"] = disposals
        image.load()
    except (OSError, EOFError):
        raise FileValidationError(
            _('File "{file_name}": Rejected due to incompatible format')
            .format(file_name=file_name)
        )

    # Encode before overwriting the file: Pillow reads animation frames from it
    buffer = io.BytesIO()
    image.save(buffer, **save_kwargs)
    data = buffer.getvalue()
    if xmp:
        data = embed_xmp(data, image_format, xmp) or data
    file.seek(0)
    file.truncate()
    file.write(data)
    file.seek(0)


def validate_upload(file_name: str, file: typing.IO, owner: User, mime_type: str) -> None:
    """Actual validation: Call all validators for the given MIME type. The app config reads
    the validators from the settings and replaces dotted paths by callables."""

    config = apps.get_app_config("filer")

    # A missing MIME type is treated like an unknown one: denied by the default
    # validators instead of raising an AttributeError below.
    mime_type = mime_type or "application/octet-stream"

    # First, check white list if provided
    if config.MIME_TYPE_WHITELIST:
        # FILER_MIME_TYPE_WHITELIST restricts the allowed MIME types to, e.g., "image/*" or "text/plain"
        for allowed_mime_type in config.MIME_TYPE_WHITELIST:
            if mime_type == allowed_mime_type:
                break
            elif "/" in allowed_mime_type and [mime_type.split("/")[0], "*"] == allowed_mime_type.split("/", 1):
                break
        else:
            # No match found <=> no break in for loop? Deny file
            deny(file_name, file, owner, mime_type)

    # Second, check upload validators
    if mime_type in config.FILE_VALIDATORS:
        for validator in config.FILE_VALIDATORS[mime_type]:
            validator(file_name, file, owner, mime_type)
