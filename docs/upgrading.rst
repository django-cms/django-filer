.. _upgrading:

Upgrading
=========

Usually upgrade procedure is straightforward: update the package and run migrations. Some versions
require special attention from the developer and here we provide upgrade instructions for such cases.


.. _storage-options-upgrade:

Storage options and existing files
----------------------------------

Filer now inherits Django's ``STORAGES['default']['OPTIONS']`` for matching
backends and honors explicit ``OPTIONS`` even when ``ENGINE`` is omitted.
Compare the old and new locations, buckets and prefixes for both originals
and thumbnails. Check private storage too, especially in legacy compatibility
mode. Explicitly selecting ``filer.storage.PrivateFileSystemStorage`` without
options now uses Filer's private directories outside legacy mode.

To keep the old location, set the previous options for each affected entry
in :ref:`FILER_STORAGES`. Use ``'OPTIONS': {}`` if the backend previously
ran without options. For private filesystem storage, an empty dictionary
removes Filer's private defaults and can put files under Django's public
``MEDIA_ROOT``. Specify the private ``location`` and ``base_url`` explicitly.

Legacy compatibility mode ignores ``FILER_STORAGES``.

To switch locations, migrate the files **before** deploying the new settings.

#. Pause uploads and other writes, including thumbnail generation. Back up
   the existing files and database.
#. Copy each affected storage's files to its new root, preserving names
   relative to the old root. For example, if the root changes from
   ``/old/media`` to ``/new/media``, copy ``/old/media/filer_public/a.jpg``
   to ``/new/media/filer_public/a.jpg``. Filer stores ``filer_public/a.jpg``
   in the database, so the stored name stays unchanged.
#. Verify the copies and ensure private files and thumbnails cannot be
   served directly. Switch settings and check that existing files and
   thumbnails open through Filer before resuming writes. Keep the old
   copies until verification is complete.


Root folder name uniqueness
---------------------------

Migration ``0019_unique_root_folder_name`` prevents duplicate root folder names
on databases supporting partial unique indexes (including PostgreSQL and SQLite).
If duplicate roots already exist, the migration stops and asks you to rename
conflicting folders before retrying. It does not rename or merge user data.
If a concurrent write creates duplicates after the initial check, constraint
creation stops with the same instructions. Pause folder writes while resolving
the conflicts and retrying the migration to avoid repeated failures.
You can find conflicts in the Django shell with:

.. code-block:: python

    from django.db.models import Count
    from filer.models import Folder

    Folder.objects.filter(parent__isnull=True).order_by().values("name").annotate(
        total=Count("pk")
    ).filter(total__gt=1)

MySQL and MariaDB do not support partial unique indexes. Django reports
``models.W036`` and skips this constraint on those backends; concurrent root
creation remains unprotected there. The existing uniqueness constraint on
non-root siblings continues to apply on all supported backends.


from 3.x to 3.6
---------------

django-filer 3.6 no longer installs an SVG renderer. It reads an SVG's size from
the document and thumbnails it by rewriting the root element, so svglib and
reportlab (roughly 14 MB, pulled in through ``easy-thumbnails[svg]``) became the
optional :ref:`optional_svg_support` extra.

Upgrading an existing environment changes nothing: ``pip install -U django-filer``
does not uninstall packages that are already there. Fresh installs and re-locked
dependency files (``uv.lock``, ``poetry.lock``, ``pip-compile`` output) do drop
them, and that is where you may notice a difference.

Only documents whose size cannot be read from the markup still need the renderer,
for example ``width="100%"`` without a ``viewBox``. Their dimensions stay unset
and the admin shows a generic image icon instead of a preview. If your project has
such files, install

.. code-block:: shell

    $ pip install django-filer\[svg\]

SVG thumbnails generated from 3.6 on are the original document rescaled rather
than a reportlab rendering of it, which preserves the vector data more faithfully.
Thumbnail file names are unchanged, so thumbnails cached by earlier versions keep
being served.


from 3.x to 3.3
---------------

django-filer version 3.3 contains a change in security policy for file uploads.
**By default, binary file or files of unknown type are not allowed to be uploaded.**
To allow upload of binary files in your project, add

.. code-block:: python

    FILER_REMOVE_FILE_VALIDATORS = [
        "application/octet-stream",
    ]

to your project's settings. Be aware that binary files always are a security risk.
See :ref:`check_virus` for more information on how to configure file upload validators,
e.g., running files through a virus checker.



from 2.x to 3.0
---------------

The dependency on django-mptt is dropped as of django-filer 3.0.

This implies that three fields are removed from the ``Folder`` model:

* ``level``
* ``lft``
* ``rght``
* ``tree_id``

Those fields were used by django-mptt for performance optimization and are
not required any more.

Also, upload restrictions exist for HTML and SVG files by default. Please
check :ref:`validation` for more details.


from 0.9.1 to 0.9.2
-------------------

From 0.9.2 ``File.name`` field is ``null=False``.

.. warning::
    Data migration in 0.9.2 changes existing null values to empty string.


from 0.8.7 to 0.9
-----------------

0.9 introduces real separation of private and public files through multiple storage backends. Public files are placed
inside ``MEDIA_ROOT``, using Djangos default file storage. Private files are now placed in their own location.
Unfortunatly the default settings in django-filer 0.8.x made all new uploads "private", but still placed them inside
``MEDIA_ROOT`` in a subfolder called ``filer_private``. In most cases these files are actually meant to be public,
so they should be moved.

.. note:: **Quick and Dirty**: set ``FILER_0_8_COMPATIBILITY_MODE=True``. It will pick up the old style settings and
          configure storage backends the way they were in 0.8. This setting is only meant to easy migration and is
          not intended to be used long-term.


Manually (SQL)
..............

*faster for many large files*

Fire up the sql-console and change ``is_public`` to ``True`` on all files in the
``filer_file`` table (``UPDATE filer_file SET is_public=1 WHERE is_public=0;``). The files will still be in
``MEDIA_ROOT/filer_private/``, but serving them should already work. Then you can move the files
into ``filer_private`` in the filesystem and update the corresponding paths in the database.


Automatic (Django)
..................

Have filer move all files between storages. This might take a while, since django will read
each file into memory and write it to the new location. Especially if you are using an external storage backend
such as *Amazon S3*, this might not be an option.
Set ``FILER_0_8_COMPATIBILITY_MODE=True`` and make sure you can access public and private files. Then run this
snippet in the django shell::

    from filer.models import File
    import sys
    for f in File.objects.filter(is_public=False):
        sys.stdout.write(u'moving %s to public storage... ' % f.id)
        f.is_public = True
        f.save()
        sys.stdout.write(u'done\n')

After running the script you can delete the ``FILER_0_8_COMPATIBILITY_MODE`` setting. If you want to use secure
downloads see :ref:`secure_downloads`.


from pre-0.9a3 develop to 0.9
-----------------------------

In develop pre-0.9a3 file path was written in the database as relative path inside `filer` directory; since 0.9a3
this is no longer the case so file must be migrate to the new paths.
Same disclaimer as 0.8x migration applies: SQL migration is much faster for large datasets.


Manually (SQL)
..............

Use whatever tool to access you database console and insert the correct directory name at the start of the `file` field.
Example::

    UPDATE filer_file SET file= 'filer_public/' || file WHERE file LIKE '20%' AND is_public=True;
    UPDATE filer_file SET file= 'filer_private/' || file WHERE file LIKE '20%' AND is_public=False;

Then you will have to move by hand the files from the `MEDIA_ROOT/filer` directory to the new public and private storage
directories


Automatic (Django)
..................
Make sure the console user can access/write public and private files.
Please note that the `"filer/"` string below should be modified if your files are not saved in `MEDIA_ROOT/filer`
Then run this snippet in the django shell::

    from filer.models import File
    import sys
    for f in File.objects.filter(is_public=True):
        sys.stdout.write(u'moving %s to public storage... ' % f.id)
        f.is_public = False
        f.file.name = "filer/%s" % f.file.name
        f.save()
        f.is_public = True
        f.save()
        sys.stdout.write(u'done\n')
    for f in File.objects.filter(is_public=False):
        sys.stdout.write(u'moving %s to private storage... ' % f.id)
        f.is_public = True
        f.file.name = "filer/%s" % f.file.name
        f.save()
        f.is_public = False
        f.save()
        sys.stdout.write(u'done\n')

Double access modification is needed to enabled automatic file move.
