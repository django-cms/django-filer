.. _settings:

Settings
========

``FILER_ENABLE_PERMISSIONS``
----------------------------

Activate the or not the Permission check on the files and folders before
displaying them in the admin. When set to ``False`` it gives all the authorization
to staff members based on standard Django model permissions.

Defaults to ``False``

``FILER_IS_PUBLIC_DEFAULT``
---------------------------

Should newly uploaded files have permission checking disabled (be public) by default.

Defaults to ``True`` (new files have permission checking disable, are public)

.. _FILER_STORAGES:

``FILER_STORAGES``
------------------

A dictionary to configure storage backends used for file storage.

e.g::

    FILER_STORAGES = {
        'public': {
            'main': {
                'ENGINE': 'filer.storage.PublicFileSystemStorage',
                'OPTIONS': {
                    'location': '/path/to/media/filer',
                    'base_url': '/media/filer/',
                },
                'UPLOAD_TO': 'filer.utils.generate_filename.randomized',
                'UPLOAD_TO_PREFIX': 'filer_public',
            },
            'thumbnails': {
                'ENGINE': 'filer.storage.PublicFileSystemStorage',
                'OPTIONS': {
                    'location': '/path/to/media/filer_thumbnails',
                    'base_url': '/media/filer_thumbnails/',
                },
            },
        },
        'private': {
            'main': {
                'ENGINE': 'filer.storage.PrivateFileSystemStorage',
                'OPTIONS': {
                    'location': '/path/to/smedia/filer',
                    'base_url': '/smedia/filer/',
                },
                'UPLOAD_TO': 'filer.utils.generate_filename.randomized',
                'UPLOAD_TO_PREFIX': 'filer_public',
            },
            'thumbnails': {
                'ENGINE': 'filer.storage.PrivateFileSystemStorage',
                'OPTIONS': {
                    'location': '/path/to/smedia/filer_thumbnails',
                    'base_url': '/smedia/filer_thumbnails/',
                },
            },
        },
    }

Defaults to FileSystemStorage in ``<MEDIA_ROOT>/filer_public/`` and ``<MEDIA_ROOT>/filer_public_thumbnails/`` for public files and
``<MEDIA_ROOT>/../smedia/filer_private/`` and ``<MEDIA_ROOT>/../smedia/filer_private_thumbnails/`` for private files.
Public storage uses the default storage's backend. This is taken from Django's ``STORAGES``
setting if it exists or, if not, from the ``DEFAULT_FILE_STORAGE`` setting for compatibility
with earlier Django versions (5.0 or below).

When a storage entry uses Django's default storage backend and does not
specify ``OPTIONS``, it inherits the options from
``STORAGES['default']['OPTIONS']``.

If ``OPTIONS`` is explicitly specified in ``FILER_STORAGES``, it replaces
the inherited options rather than merging with them. An empty dictionary
(``'OPTIONS': {}``) explicitly disables option inheritance.

Storage entries using a different backend do not inherit Django's default
storage options. Outside legacy compatibility mode, Filer's built-in private
storage retains its own default options unless explicitly overridden.

For example, given the following Django storage configuration::

    STORAGES = {
        'default': {
            'BACKEND': 'django.core.files.storage.FileSystemStorage',
            'OPTIONS': {
                'location': '/path/to/media',
                'base_url': '/media/',
            },
        },
    }

The following configuration inherits Django's default storage options for
public files, but not for public thumbnails::

    FILER_STORAGES = {
        'public': {
            'main': {},
            'thumbnails': {
                'OPTIONS': {},
            },
        },
    }

``UPLOAD_TO`` is the function to generate the path relative to the storage root. The
default generates a random path like ``1d/a5/1da50fee-5003-46a1-a191-b547125053a8/filename.jpg``. This
will be applied whenever a file is uploaded or moved between public (without permission checks) and
private (with permission checks) storages. Defaults to ``'filer.utils.generate_filename.randomized'``.

Overriding single keys is possible, for example just set your custom ``UPLOAD_TO``::

    FILER_STORAGES = {
        'public': {
            'main': {
                'UPLOAD_TO': 'my_package.generate_filer_filename.no_dirs',
            },
        },
        # same for private, or not
    }


``FILER_SERVERS``
-----------------

.. warning:: Server Backends are experimental and the API may change at any time.

A dictionary to configure server backends to serve files with permissions.

e.g::

    DEFAULT_FILER_SERVERS = {
        'private': {
            'main': {
                'ENGINE': 'filer.server.backends.default.DefaultServer',
            },
            'thumbnails': {
                'ENGINE': 'filer.server.backends.default.DefaultServer',
            }
        }
    }

Defaults to using the DefaultServer (doh)! This will serve the files with the django app.


``FILER_PAGINATE_BY``
---------------------

The number of items (Folders, Files) that should be displayed per page in
admin.

Defaults to ``100``

``FILER_SUBJECT_LOCATION_IMAGE_DEBUG``
--------------------------------------

Draws a red circle around to point in the image that was used to do the
subject location aware image cropping.

Defaults to ``False``

``FILER_ALLOW_REGULAR_USERS_TO_ADD_ROOT_FOLDERS``
-------------------------------------------------

Regular users are not allowed to create new folders at the root level, only
subfolders of already existing folders, unless this setting is set to ``True``.

Defaults to ``False``


``FILER_IMAGE_MODEL``
---------------------

Defines the dotted path to a custom Image model; please include the model name.
Example: 'my.app.models.CustomImage'

Defaults to ``False``


``FILER_CANONICAL_URL``
-----------------------

Defines the path element common to all canonical file URLs.

Defaults to ``'canonical/'``


``FILER_UPLOADER_MAX_FILES``
----------------------------

Limit of files to upload by one drag and drop event. This is to avoid
extensive accidental uploads, e.g. by dragging to root direcory onto an
upload field.

Defaults to ``100``.

``FILER_UPLOADER_CONNECTIONS``
------------------------------

Number of simultaneous AJAX uploads. Defaults to 3.

If your database backend is SQLite it would be set to 1 by default. This allows
to avoid ``database is locked`` errors on SQLite during multiple simultaneous
file uploads.

``FILER_UPLOADER_MAX_FILE_SIZE``
--------------------------------

Limits the maximal file size if set. Takes an integer (file size in MB).

Defaults to ``None``.

``FILER_MAX_IMAGE_PIXELS``
--------------------------------

Limits the maximal pixel size of the image that can be uploaded to the Filer.
It will also be lower than or equals to the MAX_IMAGE_PIXELS that Pillow's PIL allows.


``MAX_IMAGE_PIXELS = int(1024 * 1024 * 1024 // 4 // 3)``

Defaults to ``MAX_IMAGE_PIXELS``. But when set, should always be lower than the MAX_IMAGE_PIXELS limit set by Pillow.

This is useful setting to prevent decompression bomb DOS attack.

The limit applies to every image whose pixel size is known, a vector image (SVG)
included: an SVG is measured by the size it declares, and is refused just like a
raster image if that exceeds the limit.

Images whose size cannot be read are treated differently by type. For a raster
image that is itself the signature of a decompression bomb, because Pillow
reports no size for one, so it is refused. A vector image has no pixel count to
compare against, so it is stored with unset dimensions and rendered with a
generic icon in the admin.


``FILER_ADD_FILE_VALIDATORS``
-----------------------------

Dictionary that adds file upload validators for specific mime types.
See :ref:`validation`.

``FILER_REMOVE_FILE_VALIDATORS``
--------------------------------

List of default file validators to be ignored.
See :ref:`validation`.

.. warning::

    Inheriting Django's default storage options may change the effective
    storage location of files in existing installations.

    Before upgrading, check whether the inherited options change the
    storage location, bucket or container used by Filer.

    If necessary, explicitly configure the previous storage options in
    ``FILER_STORAGES``, or back up and migrate existing files to the new
    storage location while preserving their storage-relative paths.

    This change does not automatically move existing files.