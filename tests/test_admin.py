import json
import os
import unittest

import django
import django.core.files
from django import VERSION as DJANGO_VERSION
from django.apps import apps
from django.conf import settings
from django.contrib import admin
from django.contrib.admin import helpers
from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.admin.templatetags.admin_urls import admin_urlname
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.messages import ERROR, get_messages
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.forms.models import model_to_dict as model_to_dict_django
from django.http import HttpRequest, HttpResponseForbidden
from django.template import Context, Template
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils.html import escape

from easy_thumbnails.files import get_thumbnailer
from easy_thumbnails.options import ThumbnailOptions

from filer import settings as filer_settings
from filer.admin import tools
from filer.admin.folderadmin import FolderAdmin
from filer.cache import clear_folder_permission_cache
from filer.models import abstract
from filer.models.filemodels import File
from filer.models.foldermodels import Folder, FolderPermission
from filer.models.virtualitems import FolderRoot
from filer.settings import DEFERRED_THUMBNAIL_SIZES, FILER_IMAGE_MODEL, FILER_THUMBNAIL_ICON_SIZE
from filer.templatetags.filer_admin_tags import (
    django_version_gte,
    file_icon_url,
    get_aspect_ratio_and_download_url,
)
from filer.thumbnail_processors import normalize_subject_location
from filer.utils.compatibility import PILImage
from filer.utils.loader import load_model
from tests.helpers import SettingsOverride, create_folder_structure, create_image, create_superuser
from tests.utils.extended_app.models import ExtImage, Video


Image = load_model(FILER_IMAGE_MODEL)
User = get_user_model()


def model_to_dict(instance, **kwargs):
    if kwargs.pop('all'):
        kwargs['fields'] = [field.name for field in instance._meta.fields]
    return model_to_dict_django(instance, **kwargs)


class FilerFolderAdminUrlsTests(TestCase):
    def setUp(self):
        self.superuser = create_superuser()
        self.client.login(username='admin', password='secret')

    def tearDown(self):
        self.client.logout()

    def test_filer_app_index_get(self):
        response = self.client.get(reverse('admin:app_list', args=('filer',)))
        self.assertEqual(response.status_code, 200)

    def test_filer_make_root_folder_get(self):
        response = self.client.get(reverse('admin:filer-directory_listing-make_root_folder') + "?_popup=1")
        self.assertEqual(response.status_code, 200)

    def test_filer_make_root_folder_get_no_param(self):
        response = self.client.get(reverse('admin:filer-directory_listing-make_root_folder'))
        self.assertEqual(response.status_code, 200)

    def test_filer_make_root_folder_post(self):
        FOLDER_NAME = "root folder 1"
        self.assertEqual(Folder.objects.count(), 0)
        response = self.client.post(
            reverse('admin:filer-directory_listing-make_root_folder'), {
                "name": FOLDER_NAME,
            }
        )
        self.assertEqual(Folder.objects.count(), 1)
        self.assertEqual(Folder.objects.all()[0].name, FOLDER_NAME)
        # TODO: not sure why the status code is 200
        self.assertEqual(response.status_code, 200)

    def test_filer_make_root_folder_post_with_name_of_subfolder(self):
        parent = Folder.objects.create(name="parent")
        Folder.objects.create(name="sub", parent=parent)
        url = reverse('admin:filer-directory_listing-make_root_folder')

        with SettingsOverride(filer_settings, FILER_ENABLE_PERMISSIONS=True):
            # A subfolder with the same name does not block a new root folder
            response = self.client.post(url, {"name": "sub"})
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "Folder with this name already exists.")
            self.assertTrue(Folder.objects.filter(parent__isnull=True, name="sub").exists())

            # A root folder with the same name does
            response = self.client.post(url, {"name": "sub"})
            self.assertContains(response, "Folder with this name already exists.")
            self.assertEqual(Folder.objects.filter(parent__isnull=True, name="sub").count(), 1)

    def test_filer_remember_last_opened_directory(self):
        folder = Folder.objects.create(name='remember me please')

        get_last_folder = lambda: self.client.get(reverse('admin:filer-directory_listing-last'), follow=True)  # noqa

        self.client.get(reverse('admin:filer-directory_listing', kwargs={'folder_id': folder.id}))
        self.assertEqual(int(self.client.session['filer_last_folder_id']), folder.id)

        self.assertEqual(get_last_folder().context['folder'], folder)

        # let's test fallback
        folder.delete()
        self.assertTrue(isinstance(get_last_folder().context['folder'], FolderRoot))

    def test_filer_directory_listing_root_empty_get(self):
        response = self.client.get(reverse('admin:filer-directory_listing-root'))
        self.assertEqual(response.status_code, 200)

    def test_filer_directory_listing_root_get(self):
        create_folder_structure(depth=3, sibling=2, parent=None)
        response = self.client.get(reverse('admin:filer-directory_listing-root'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['folder'].children.count(), 6)

    def test_filer_directory_listing_performance(self):
        # Any number of images > then the number of allowed queries to ensure that images do not trigger individual
        # queries.
        images = 10

        thumbnail_urls = []
        for i in range(images):
            filename = f'test_image_{i}.jpg'
            os_filename = os.path.join(settings.FILE_UPLOAD_TEMP_DIR, filename)
            create_image().save(os_filename, 'JPEG')
            with open(os_filename, 'rb') as f:
                file_obj = django.core.files.File(f, name=filename)
                image_obj = Image.objects.create(owner=self.superuser, original_filename=filename, file=file_obj, mime_type='image/jpeg')
                image_obj.save()
                thumbnailer = get_thumbnailer(image_obj)
                thumbnail_options = ThumbnailOptions({"size": (40, 40), "crop": True})
                thumbnail_urls.append(thumbnailer.get_thumbnail(thumbnail_options).url)

        self.assertEqual(Image.objects.count(), images)
        # Polymorphic resolves content types once per process: warm that cache so
        # that the query count does not depend on which tests ran before
        self.client.get(reverse('admin:filer-directory_listing-unfiled_images'))
        with self.assertNumQueries(4):
            # Expected queries:
            # 1. Authentication check
            # 2. Count files without materializing the directory
            # 3. Load the page and thumbnail annotations
            # 4. Select polymorphic image and owner data
            response = self.client.get(reverse('admin:filer-directory_listing-unfiled_images'))
        self.assertContains(response, "test_image_0.jpg")
        self.assertContains(response, "/media/my-preferred-base-url-for-source-files/")
        self.assertContains(response, "/media/my-preferred-base-url-for-thumbnails/")
        for thumbnail_url in thumbnail_urls:
            self.assertContains(response, thumbnail_url)

    def test_folder_counts_batched(self):
        parent = Folder.objects.create(name='parent')
        populated = Folder.objects.create(name='populated', parent=parent)
        empty = Folder.objects.create(name='empty', parent=parent)
        Folder.objects.bulk_create([
            Folder(name=f'child-{index}', parent=populated) for index in range(2)
        ])
        File.objects.bulk_create([
            File(name=f'file-{index}', folder=populated) for index in range(3)
        ])
        request = RequestFactory().get('/')
        request.user = self.superuser
        request.session = {}
        folder_admin = admin.site._registry[Folder]

        for query in ('', 'p', 'empty'):
            with self.subTest(query=query):
                request.GET = request.GET.copy()
                request.GET['q'] = query
                response = folder_admin.directory_listing(request, parent.pk)
                folders = list(response.context_data['folder_children'])

                # Counts must be available without per-folder queries, including search.
                with self.assertNumQueries(0):
                    counts = {folder.pk: (folder.children_count, folder.file_count) for folder in folders}

                if query != 'empty':
                    self.assertEqual(counts[populated.pk], (2, 3))
                if query != 'p':
                    self.assertEqual(counts[empty.pk], (0, 0))

    def test_validate_no_duplicate_folders(self):
        FOLDER_NAME = "root folder 1"
        self.assertEqual(Folder.objects.count(), 0)
        response = self.client.post(
            reverse('admin:filer-directory_listing-make_root_folder'), {
                "name": FOLDER_NAME,
                "_popup": 1
            }
        )
        self.assertEqual(Folder.objects.count(), 1)
        self.assertEqual(Folder.objects.all()[0].name, FOLDER_NAME)
        # and create another one
        response = self.client.post(
            reverse('admin:filer-directory_listing-make_root_folder'),
            {"name": FOLDER_NAME, "_popup": 1}
        )
        # second folder didn't get created
        self.assertEqual(Folder.objects.count(), 1)
        self.assertContains(response, 'Folder with this name already exists')

    def test_validate_no_duplicate_folders_on_rename(self):
        self.assertEqual(Folder.objects.count(), 0)
        response = self.client.post(
            reverse('admin:filer-directory_listing-make_root_folder'), {
                "name": "foo",
                "_popup": 1
            }
        )
        self.assertEqual(Folder.objects.count(), 1)
        self.assertEqual(Folder.objects.all()[0].name, "foo")
        # and create another one
        response = self.client.post(
            reverse('admin:filer-directory_listing-make_root_folder'), {
                "name": "bar",
                "_popup": 1
            }
        )
        self.assertEqual(Folder.objects.count(), 2)
        bar = Folder.objects.get(name="bar")
        admin_url = reverse("admin:filer_folder_change", args=(bar.pk, ))
        response = self.client.post(admin_url, {"name": "foo", "_popup": 1})
        self.assertContains(response, 'Folder with this name already exists')
        # refresh from db and validate that it's name didn't change
        bar = Folder.objects.get(pk=bar.pk)
        self.assertEqual(bar.name, "bar")

    def test_change_folder_owner_keep_name(self):
        folder = Folder.objects.create(name='foobar')
        another_superuser = User.objects.create_superuser(
            'gigi', 'admin@ignore.com', 'secret')
        admin_url = reverse("admin:filer_folder_change", args=(folder.pk, ))
        response = self.client.post(admin_url, {
            'owner': another_superuser.pk,
            'name': 'foobar',
            '_continue': 'Save and continue editing'
        })
        # successful POST returns a redirect
        self.assertEqual(response.status_code, 302)
        folder = Folder.objects.get(pk=folder.pk)
        self.assertEqual(folder.owner.pk, another_superuser.pk)

    def test_folder_admin_uses_admin_context(self):
        folder = Folder.objects.create(name='foo')
        url = reverse('admin:filer-directory_listing', kwargs={
            'folder_id': folder.id})
        response = self.client.get(url)
        self.assertTrue('site_header' in response.context)
        self.assertTrue('site_title' in response.context)

    def test_folder_list_actions(self):
        Folder.objects.create(name='foo')
        actions = [
            'Delete selected files and/or folders',
            'Move selected files and/or folders',
            'Copy selected files and/or folders',
            'Resize selected images',
            'Rename files',
        ]

        with SettingsOverride(filer_settings, FILER_ENABLE_PERMISSIONS=False):
            response = self.client.get(reverse('admin:filer-directory_listing-root'))

            for action in actions:
                self.assertContains(response, action)

        actions_with_permissions = [
            'Disable permissions for selected files',
            'Enable permissions for selected files',
        ]

        with SettingsOverride(filer_settings, FILER_ENABLE_PERMISSIONS=True):
            response = self.client.get(reverse('admin:filer-directory_listing-root'))

            for action in (actions_with_permissions + actions):
                self.assertContains(response, action)

    def test_filer_list_type_query_string(self):
        response = self.client.get(reverse('admin:filer-directory_listing-root') + "?_list_type=th")
        self.assertContains(response, 'navigator-thumbnail-list')

        response = self.client.get(reverse('admin:filer-directory_listing-root') + "?_list_type=tb")
        self.assertContains(response, 'navigator-table')

    def test_filer_list_type_setting(self):
        with SettingsOverride(filer_settings, FILER_FOLDER_ADMIN_DEFAULT_LIST_TYPE='th'):
            response = self.client.get(reverse('admin:filer-directory_listing-root'))
            self.assertContains(response, 'navigator-thumbnail-list')

    def test_filer_list_type_setting_when_user_set_wrong_choice(self):
        # If choice not exists then it should set table view as default
        with SettingsOverride(settings, FILER_FOLDER_ADMIN_DEFAULT_LIST_TYPE='qwerty'):
            # `settings` instead of `filer_settings` to give chance filer_settings
            # conditional to fire up
            response = self.client.get(reverse('admin:filer-directory_listing-root'))
            self.assertContains(response, 'navigator-table')

    def test_filer_list_type_setting_when_use_wrong_query_string_choice(self):
        # If list type in query string not exists show default list type
        with SettingsOverride(filer_settings, FILER_FOLDER_ADMIN_DEFAULT_LIST_TYPE='th'):
            response = self.client.get(reverse('admin:filer-directory_listing-root') + "?_list_type=qwerty")
            self.assertContains(response, 'navigator-thumbnail-list')


class FilerImageAdminUrlsTests(TestCase):
    def setUp(self):
        self.superuser = create_superuser()
        self.client.login(username='admin', password='secret')
        self.img = create_image()
        self.image_name = 'test_file.jpg'
        self.filename = os.path.join(settings.FILE_UPLOAD_TEMP_DIR, self.image_name)
        self.img.save(self.filename, 'JPEG')
        with open(self.filename, 'rb') as upload:
            self.file_object = Image.objects.create(file=django.core.files.File(upload, name=self.image_name))

    def tearDown(self):
        self.client.logout()
        os.remove(self.filename)

    def test_icon_view_sizes(self):
        """Redirects are issued for accepted thumbnail sizes and 404 otherwise"""
        test_set = tuple((size, 302) for size in DEFERRED_THUMBNAIL_SIZES)
        test_set += (50, 404), (90, 404), (640, 404)
        for size, expected_status in test_set:
            url = reverse('admin:filer_file_fileicon', kwargs={
                'file_id': self.file_object.pk,
                'size': size,
            })
            response = self.client.get(url)
            self.assertEqual(response.status_code, expected_status)
            if response.status_code == 302:  # redirect
                # Redirects to a media file
                self.assertIn("/media/", response["Location"])
                # Does not redirect to a static file
                self.assertNotIn("/static/", response["Location"])

    def test_focal_point_only_where_it_can_be_saved(self):
        """The preview doubles as focal point widget only if the form has the field"""
        # The image admin offers the subject location, so the preview is a focal point
        response = self.client.get(reverse(admin_urlname(Image._meta, 'change'),
                                           kwargs={'object_id': self.file_object.pk}))

        self.assertContains(response, 'id="id_subject_location"')
        self.assertContains(response, 'js-focal-point')
        self.assertContains(response, 'data-location-selector="#id_subject_location"')

        # The file admin shows the same image but has no subject location field:
        # a focal point there would silently drop what the user does (#1579)
        response = self.client.get(reverse(admin_urlname(File._meta, 'change'),
                                           kwargs={'object_id': self.file_object.pk}))

        self.assertNotContains(response, 'id="id_subject_location"')
        self.assertNotContains(response, 'js-focal-point')
        # ... the preview itself is still shown
        self.assertContains(response, 'width="210"')

    def test_missing_file(self):
        """Directory shows static icon for missing files"""
        image = Image.objects.create(
            owner=self.superuser,
            original_filename="some-image.jpg",
        )
        url = reverse('admin:filer_file_fileicon', kwargs={
            'file_id': image.pk,
            'size': 80,
        })

        response = self.client.get(url)

        self.assertEqual(response.status_code, 302)
        self.assertIn("icons/file-missing.svg", response["Location"])

    def test_icon_view_palette_gif(self):
        """A palette-mode GIF generates a JPEG thumbnail with ``colorspace`` (#1601)

        The ``colorspace`` processor converts the palette ("P") image to RGB, so
        the JPEG thumbnail can be written and a real thumbnail is returned.
        """
        gif_name = 'palette.gif'
        gif_path = os.path.join(settings.FILE_UPLOAD_TEMP_DIR, gif_name)
        create_image(mode='P', size=(200, 150)).save(gif_path, 'GIF')
        try:
            with open(gif_path, 'rb') as upload:
                image = Image.objects.create(
                    file=django.core.files.File(upload, name=gif_name),
                )
            url = reverse('admin:filer_file_fileicon', kwargs={
                'file_id': image.pk,
                'size': 80,
            })
            response = self.client.get(url)

            self.assertEqual(response.status_code, 302)
            # A real (media) thumbnail is generated, not the missing-file icon.
            self.assertIn("/media/", response["Location"])
            self.assertNotIn("icons/file-missing.svg", response["Location"])
        finally:
            os.remove(gif_path)

    def test_icon_view_unencodable_image(self):
        """Icon generation degrades gracefully when a thumbnail can't be encoded (#1601)

        If ``colorspace`` is not part of ``THUMBNAIL_PROCESSORS``, a palette-mode
        ("P") GIF reaches the JPEG encoder unchanged and raises
        ``OSError: cannot write mode P as JPEG``. The icon view must fall back to
        the missing-file icon instead of returning a 500.
        """
        gif_name = 'palette.gif'
        gif_path = os.path.join(settings.FILE_UPLOAD_TEMP_DIR, gif_name)
        create_image(mode='P', size=(200, 150)).save(gif_path, 'GIF')
        try:
            with open(gif_path, 'rb') as upload:
                image = Image.objects.create(
                    file=django.core.files.File(upload, name=gif_name),
                )
            url = reverse('admin:filer_file_fileicon', kwargs={
                'file_id': image.pk,
                'size': 80,
            })
            with SettingsOverride(settings, THUMBNAIL_PROCESSORS=(
                'easy_thumbnails.processors.autocrop',
                'filer.thumbnail_processors.scale_and_crop_with_subject_location',
                'easy_thumbnails.processors.filters',
            )):
                response = self.client.get(url)

            self.assertEqual(response.status_code, 302)
            self.assertIn("icons/file-missing.svg", response["Location"])
        finally:
            os.remove(gif_path)

    def test_icon_view_non_image(self):
        """Getting an icon for a non-image results in a 404"""
        file = File.objects.create(
            owner=self.superuser,
            original_filename="some-file.xyz",
        )
        url = reverse('admin:filer_file_fileicon', kwargs={
            'file_id': file.pk,
            'size': 80,
        })

        response = self.client.get(url)

        self.assertEqual(response.status_code, 404)

    def test_detail_view_missing_file(self):
        """Detail view shows static icon for missing file"""
        image = Image.objects.create(
            owner=self.superuser,
            original_filename="some-image.jpg",
        )
        image._width = 50
        image._height = 200
        image.save()

        url = reverse(admin_urlname(Image._meta, 'change'), kwargs={
            'object_id': image.pk,
        })

        response = self.client.get(url)

        self.assertContains(response, "icons/file-missing.svg")
        self.assertContains(response, 'width="210"')
        self.assertContains(response, 'height="210"')
        self.assertContains(response, 'alt="File is missing"')

    def test_image_expand_link_in_change_view(self):
        files = [
            # Files can use the same contents for this test - it's the MIME type that counts
            File.objects.create(owner=self.superuser, original_filename='some-file.txt', file=self.file_object.file),
            Image.objects.create(owner=self.superuser, original_filename='some-image.jpg'),  # missing file
            Image.objects.create(owner=self.superuser, original_filename='some-image.jpg', file=self.file_object.file),
            Image.objects.create(owner=self.superuser, original_filename='some-image.svg', file=self.file_object.file),
            # SVGs are not necessarily stored as Image, see #1590
            File.objects.create(owner=self.superuser, original_filename='some-file.svg', file=self.file_object.file),
        ]
        test_set = [
            (files[0], 'text/plain', False),
            (files[1], 'image/jpeg', False),
            (files[2], 'image/jpeg', True),
            (files[3], 'image/svg+xml', True),
            (files[4], 'image/svg+xml', True),
        ]
        for file, mime_type, has_expand_link in test_set:
            file.mime_type = mime_type
            file.save()
            models = [File]
            if isinstance(file, Image):
                models.append(Image)
            for model in models:
                response = self.client.get(reverse(admin_urlname(model._meta, 'change'),
                                                   kwargs={'object_id': file.pk}))
                if not has_expand_link:
                    self.assertNotContains(response, 'filer-icon-expand')
                elif 'svg' in mime_type:
                    # Each admin links to its own expand view, so that the file can be
                    # looked up by the model the admin is registered for
                    expected_url = reverse(admin_urlname(model._meta, 'expand'), args=(file.pk,))
                    self.assertContains(response, f'href="{expected_url}"')
                else:
                    self.assertContains(response, f'href="{file.file.url}"')

    def test_image_expand_view(self):
        url = reverse(admin_urlname(Image._meta, 'expand'), kwargs={
            'file_id': self.file_object.pk
        })
        original_url = self.file_object.url

        response = self.client.get(url)

        self.assertEqual(url, self.file_object.get_admin_expand_view_url())
        self.assertContains(
            response,
            f"""<img id="img" src="{original_url}" alt="{escape(self.file_object.label)}" """
        )
        self.assertContains(response, f"<title>{escape(self.file_object.label)}</title>")
        self.assertContains(response, '<html lang="')

    def test_file_expand_view(self):
        """SVGs stored as File (not Image) have an expand view, too, see #1590"""
        file = File.objects.create(
            owner=self.superuser,
            original_filename='some-file.svg',
            file=self.file_object.file,
            mime_type='image/svg+xml',
        )
        url = reverse(admin_urlname(File._meta, 'expand'), kwargs={'file_id': file.pk})

        response = self.client.get(url)

        self.assertEqual(url, file.get_admin_expand_view_url())
        self.assertContains(
            response,
            f"""<img id="img" src="{file.url}" alt="{escape(file.label)}" """
        )

    def test_expand_view_requires_read_permission(self):
        """The expand view does not disclose files the user may not read"""
        file = File.objects.create(
            owner=self.superuser,
            original_filename='some-file.svg',
            file=self.file_object.file,
            mime_type='image/svg+xml',
            folder=Folder.objects.create(name='svgs', owner=self.superuser),
        )
        url = reverse(admin_urlname(File._meta, 'expand'), kwargs={'file_id': file.pk})

        with unittest.mock.patch.object(File, 'has_read_permission', return_value=False):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 404)

    def test_directory_listing_with_svg_file(self):
        """A folder containing an SVG stored as File can be listed, see #1590"""
        folder = Folder.objects.create(name='svgs', owner=self.superuser)
        file = File.objects.create(
            owner=self.superuser,
            original_filename='some-file.svg',
            file=self.file_object.file,
            folder=folder,
        )
        # The MIME type is what counts, it is reset when the file contents change
        file.mime_type = 'image/svg+xml'
        file.save()

        response = self.client.get(reverse('admin:filer-directory_listing',
                                           kwargs={'folder_id': folder.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            reverse(admin_urlname(File._meta, 'expand'), args=(file.pk,)),
        )


class FilerClipboardAdminUrlsTests(TestCase):
    def setUp(self):
        self.superuser = create_superuser()
        self.client.login(username='admin', password='secret')
        self.img = create_image()
        self.image_name = 'test_file.jpg'
        self.filename = os.path.join(settings.FILE_UPLOAD_TEMP_DIR, self.image_name)
        self.img.save(self.filename, 'JPEG')
        self.video = create_image()
        self.video_name = 'test_file.mov'
        self.video_filename = os.path.join(settings.FILE_UPLOAD_TEMP_DIR, self.video_name)
        self.video.save(self.video_filename, 'JPEG')
        self.binary_name = 'aaa.bin'
        self.binary_filename = os.path.join(settings.FILE_UPLOAD_TEMP_DIR, self.binary_name)
        with open(self.binary_filename, 'wb') as fh:
            fh.write(bytearray(100 * b'a'))
        super().setUp()

    def tearDown(self):
        self.client.logout()
        os.remove(self.filename)
        os.remove(self.video_filename)
        super().tearDown()

    def test_filer_ajax_upload_malformed_request(self):
        """
        A request the upload handlers cannot parse is answered with 400 and a
        generic message: the exception text describes an internal protocol
        violation and must not be echoed back to the client.
        """
        from filer.admin.clipboardadmin import UPLOAD_ERROR

        url = reverse('admin:filer-ajax_upload')
        with self.assertLogs('filer.admin.clipboardadmin', level='WARNING') as logs:
            response = self.client.post(url, data={})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.content.decode('utf-8')),
            {'error': str(UPLOAD_ERROR)},
        )
        # The internal reason is logged, not returned
        self.assertNotIn('Bad Upload', response.content.decode('utf-8'))
        self.assertIn('Bad Upload', '\n'.join(logs.output))
        self.assertEqual(File.objects.count(), 0)

    def test_filer_upload_file(self, extra_headers={}):
        self.assertEqual(Image.objects.count(), 0)
        folder = Folder.objects.create(name='foo')
        with open(self.filename, 'rb') as fh:
            file_obj = django.core.files.File(fh)
            url = reverse('admin:filer-ajax_upload', kwargs={'folder_id': folder.pk})
            post_data = {
                'Filename': self.image_name,
                'Filedata': file_obj,
                'jsessionid': self.client.session.session_key
            }
            self.client.post(url, post_data, **extra_headers)

        self.assertEqual(Image.objects.count(), 1)
        self.assertEqual(Image.objects.all()[0].original_filename,
                         self.image_name)

    def test_filer_upload_response(self):
        """The upload response carries what the file widget needs to show the new file"""
        folder = Folder.objects.create(name='foo')
        with open(self.filename, 'rb') as fh:
            file_obj = django.core.files.File(fh)
            url = reverse('admin:filer-ajax_upload', kwargs={'folder_id': folder.pk})
            response = self.client.post(url, {
                'Filename': self.image_name,
                'Filedata': file_obj,
                'jsessionid': self.client.session.session_key,
            })

        image = Image.objects.get()
        self.assertEqual(
            json.loads(response.content.decode('utf-8')),
            {
                'thumbnail': None,
                'alt_text': '',
                'label': str(image),
                'file_id': image.pk,
                'change_url': image.get_admin_change_url(),
                'thumbnail_180': reverse('admin:filer_image_fileicon',
                                         args=(image.pk, FILER_THUMBNAIL_ICON_SIZE)),
                'original_image': image.url,
            },
        )

    def test_filer_upload_video(self, extra_headers={}):
        with SettingsOverride(filer_settings, FILER_FILE_MODELS=(
            'extended_app.ExtImage',
            'extended_app.Video',
            'filer.Image',
            'filer.File'
        )):
            self.assertEqual(Video.objects.count(), 0)
            folder = Folder.objects.create(name='foo')
            with open(self.video_filename, 'rb') as fh:
                file_obj = django.core.files.File(fh)
                url = reverse('admin:filer-ajax_upload', kwargs={'folder_id': folder.pk})
                post_data = {
                    'Filename': self.video_name,
                    'Filedata': file_obj,
                    'jsessionid': self.client.session.session_key
                }
                self.client.post(url, post_data, **extra_headers)

            self.assertEqual(Video.objects.count(), 1)
            self.assertEqual(Video.objects.all()[0].original_filename, self.video_name)

    def test_filer_upload_extimage(self, extra_headers={}):
        with SettingsOverride(filer_settings, FILER_FILE_MODELS=(
            'extended_app.ExtImage',
            'extended_app.Video',
            'filer.Image',
            'filer.File'
        )):
            self.assertEqual(ExtImage.objects.count(), 0)
            folder = Folder.objects.create(name='foo')
            with open(self.filename, 'rb') as fh:
                file_obj = django.core.files.File(fh)
                url = reverse('admin:filer-ajax_upload', kwargs={'folder_id': folder.pk})
                post_data = {
                    'Filename': self.image_name,
                    'Filedata': file_obj,
                    'jsessionid': self.client.session.session_key
                }
                self.client.post(url, post_data, **extra_headers)

            self.assertEqual(ExtImage.objects.count(), 1)
            self.assertEqual(ExtImage.objects.all()[0].original_filename, self.image_name)

    def test_filer_upload_file_no_folder(self, extra_headers={}):
        self.assertEqual(Image.objects.count(), 0)
        with open(self.filename, 'rb') as fh:
            file_obj = django.core.files.File(fh)
            url = reverse('admin:filer-ajax_upload')
            post_data = {
                'Filename': self.image_name,
                'Filedata': file_obj,
                'jsessionid': self.client.session.session_key
            }
            response = self.client.post(url, post_data, **extra_headers)  # noqa
            self.assertEqual(Image.objects.count(), 1)
            stored_image = Image.objects.first()
            self.assertEqual(stored_image.original_filename, self.image_name)
            self.assertEqual(stored_image.mime_type, 'image/jpeg')

    def test_filer_upload_binary_data(self, extra_headers={}):
        config = apps.get_app_config("filer")

        validators = config.FILE_VALIDATORS  # Remember the validators
        config.FILE_VALIDATORS = {}  # Remove deny for application/octet-stream
        self.assertEqual(File.objects.count(), 0)
        with open(self.binary_filename, 'rb') as fh:
            file_obj = django.core.files.File(fh)
            url = reverse('admin:filer-ajax_upload')
            post_data = {
                'Filename': self.binary_name,
                'Filedata': file_obj,
                'jsessionid': self.client.session.session_key
            }
            self.client.post(url, post_data, **extra_headers)
            config.FILE_VALIDATORS = validators  # Reset validators

            self.assertEqual(Image.objects.count(), 0)
            self.assertEqual(File.objects.count(), 1)
            stored_file = File.objects.first()
            self.assertEqual(stored_file.original_filename, self.binary_name)
            self.assertEqual(stored_file.mime_type, 'application/octet-stream')

    def test_filer_upload_binary_data_fails_by_default(self, extra_headers={}):
        self.assertEqual(File.objects.count(), 0)
        with open(self.binary_filename, 'rb') as fh:
            file_obj = django.core.files.File(fh)
            url = reverse('admin:filer-ajax_upload')
            post_data = {
                'Filename': self.binary_name,
                'Filedata': file_obj,
                'jsessionid': self.client.session.session_key
            }
            self.client.post(url, post_data, **extra_headers)

            self.assertEqual(Image.objects.count(), 0)
            self.assertEqual(File.objects.count(), 0)

    def test_filer_ajax_upload_file(self):
        self.assertEqual(Image.objects.count(), 0)
        folder = Folder.objects.create(name='foo')
        with open(self.filename, 'rb') as fh:
            file_obj = django.core.files.File(fh)
            url = reverse(
                'admin:filer-ajax_upload',
                kwargs={'folder_id': folder.pk}
            ) + '?filename=%s' % self.image_name
            response = self.client.post(  # noqa
                url,
                data=file_obj.read(),
                content_type='image/jpeg',
                **{'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
            )
        self.assertEqual(Image.objects.count(), 1)
        stored_image = Image.objects.first()
        self.assertEqual(stored_image.original_filename, self.image_name)
        self.assertEqual(stored_image.mime_type, 'image/jpeg')

    @unittest.skipUnless(
        ".avif" in PILImage.registered_extensions(),
        "Pillow does not support AVIF",
    )
    def test_filer_ajax_upload_avif_file(self):
        """AVIF uploads are recognized as images (and thumbnailed) if Pillow can
        decode them, see https://github.com/django-cms/django-filer/issues/1560"""
        self.assertEqual(Image.objects.count(), 0)
        folder = Folder.objects.create(name='foo')
        avif_name = 'test_file.avif'
        avif_filename = os.path.join(settings.FILE_UPLOAD_TEMP_DIR, avif_name)
        self.img.save(avif_filename, 'AVIF')
        try:
            with open(avif_filename, 'rb') as fh:
                url = reverse(
                    'admin:filer-ajax_upload',
                    kwargs={'folder_id': folder.pk}
                ) + '?filename=%s' % avif_name
                self.client.post(
                    url,
                    data=fh.read(),
                    content_type='image/avif',
                    **{'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
                )
        finally:
            os.remove(avif_filename)

        self.assertEqual(Image.objects.count(), 1)
        stored_image = Image.objects.first()
        self.assertEqual(stored_image.original_filename, avif_name)
        self.assertEqual(stored_image.mime_type, 'image/avif')
        self.assertEqual((stored_image.width, stored_image.height), self.img.size)
        # Thumbnails are generated from the avif original
        self.assertTrue(stored_image.icons)

    def test_filer_ajax_decompression_bomb(self):
        DEFAULT_MAX_IMAGE_PIXELS = abstract.FILER_MAX_IMAGE_PIXELS
        try:
            abstract.FILER_MAX_IMAGE_PIXELS = 800 * 200  # Triggers error
            self.assertEqual(Image.objects.count(), 0)
            folder = Folder.objects.create(name='foo')
            with open(self.filename, 'rb') as fh:
                file_obj = django.core.files.File(fh)
                url = reverse(
                    'admin:filer-ajax_upload',
                    kwargs={'folder_id': folder.pk}
                ) + '?filename=%s' % self.image_name
                response = self.client.post(
                    url,
                    data=file_obj.read(),
                    content_type='image/jpeg',
                    **{'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
                )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(Image.objects.count(), 0)
            self.assertIn("error", json.loads(response.content.decode("utf-8")))
            messages = list(get_messages(response.wsgi_request))
            self.assertEqual(len(messages), 1)
            self.assertEqual(messages[0].level, ERROR)

            abstract.FILER_MAX_IMAGE_PIXELS = 800 * 300  # Triggers warning
            folder = Folder.objects.create(name='warning')
            with open(self.filename, 'rb') as fh:
                file_obj = django.core.files.File(fh)
                url = reverse(
                    'admin:filer-ajax_upload',
                    kwargs={'folder_id': folder.pk}
                ) + '?filename=%s' % self.image_name
                response = self.client.post(
                    url,
                    data=file_obj.read(),
                    content_type='image/jpeg',
                    **{'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
                )
            self.assertEqual(response.status_code, 400)
            messages = list(get_messages(response.wsgi_request))
            self.assertEqual(len(messages), 2)  # One more message
            self.assertEqual(messages[1].level, ERROR)
            self.assertEqual(Image.objects.count(), 0)
        finally:
            # Restore in a finally: FILER_MAX_IMAGE_PIXELS is a module global, so a
            # failing assertion would otherwise leak it into every later test.
            abstract.FILER_MAX_IMAGE_PIXELS = DEFAULT_MAX_IMAGE_PIXELS

    def test_filer_upload_error_message_only_for_uploaders_without_inline_errors(self):
        """filer's own uploaders show errors themselves; a session message would repeat
        the error after the listing reloads"""
        folder = Folder.objects.create(name='foo')
        url = reverse('admin:filer-ajax_upload', kwargs={'folder_id': folder.pk})
        empty_file = SimpleUploadedFile('empty.html', b'', content_type='text/html')

        response = self.client.post(url, {'file': empty_file}, HTTP_X_FILER_INLINE_ERRORS='1')

        self.assertEqual(response.status_code, 400)
        self.assertIn('empty', json.loads(response.content.decode('utf-8'))['error'])
        self.assertEqual(list(get_messages(response.wsgi_request)), [])

        empty_file = SimpleUploadedFile('empty.html', b'', content_type='text/html')
        response = self.client.post(url, {'file': empty_file})

        self.assertEqual(response.status_code, 400)
        messages = list(get_messages(response.wsgi_request))
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].level, ERROR)

    def test_filer_max_pixel_deactivation(self):
        from django.core.checks import Warning

        DEFAULT_MAX_IMAGE_PIXELS = abstract.FILER_MAX_IMAGE_PIXELS
        abstract.FILER_MAX_IMAGE_PIXELS = None  # Deactivate

        self.assertEqual(Image.objects.count(), 0)
        folder = Folder.objects.create(name='foo')
        with open(self.filename, 'rb') as fh:
            file_obj = django.core.files.File(fh)
            url = reverse(
                'admin:filer-ajax_upload',
                kwargs={'folder_id': folder.pk}
            ) + '?filename=%s' % self.image_name
            self.client.post(
                url,
                data=file_obj.read(),
                content_type='image/jpeg',
                **{'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
            )
        self.assertEqual(Image.objects.count(), 1)  # Success
        check_result = abstract.max_pixel_setting_check(None)
        self.assertEqual(len(check_result), 1)
        self.assertIsInstance(check_result[0], Warning)

        abstract.FILER_MAX_IMAGE_PIXELS = DEFAULT_MAX_IMAGE_PIXELS

    def test_filer_ajax_upload_file_using_content_type(self):
        self.assertEqual(Image.objects.count(), 0)
        folder = Folder.objects.create(name='foo')
        with open(self.binary_filename, 'rb') as fh:
            file_obj = django.core.files.File(fh)
            url = reverse(
                'admin:filer-ajax_upload',
                kwargs={'folder_id': folder.pk}
            ) + '?filename=renamed.pdf'
            self.client.post(
                url,
                data=file_obj.read(),
                content_type='application/pdf',
                **{'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
            )
        self.assertEqual(Image.objects.count(), 0)
        self.assertEqual(File.objects.count(), 1)
        stored_file = File.objects.first()
        self.assertEqual(stored_file.original_filename, 'renamed.pdf')
        self.assertEqual(stored_file.mime_type, 'application/pdf')

    def test_filer_ajax_upload_file_no_folder(self):
        self.assertEqual(Image.objects.count(), 0)
        with open(self.filename, 'rb') as fh:
            file_obj = django.core.files.File(fh)
            url = reverse(
                'admin:filer-ajax_upload'
            ) + '?filename=%s' % self.image_name
            self.client.post(
                url,
                data=file_obj.read(),
                content_type='image/jpeg',
                **{'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
            )
        self.assertEqual(Image.objects.count(), 1)
        stored_image = Image.objects.first()
        self.assertEqual(stored_image.original_filename, self.image_name)
        self.assertEqual(stored_image.mime_type, 'image/jpeg')

    def test_filer_upload_file_error(self, extra_headers={}):
        self.assertEqual(Image.objects.count(), 0)
        folder = Folder.objects.create(name='foo')
        with open(self.filename, 'rb') as fh:
            file_obj = django.core.files.File(fh)
            url = reverse('admin:filer-ajax_upload',
                          kwargs={'folder_id': folder.pk + 1})
            post_data = {
                'Filename': self.image_name,
                'Filedata': file_obj,
                'jsessionid': self.client.session.session_key
            }
            response = self.client.post(url, post_data, **extra_headers)
        from filer.admin.clipboardadmin import NO_FOLDER_ERROR
        self.assertContains(response, NO_FOLDER_ERROR, status_code=400)
        self.assertEqual(Image.objects.count(), 0)

    def test_filer_ajax_upload_file_error(self):
        self.assertEqual(Image.objects.count(), 0)
        folder = Folder.objects.create(name='foo')
        with open(self.filename, 'rb') as fh:
            file_obj = django.core.files.File(fh)
            url = reverse(
                'admin:filer-ajax_upload',
                kwargs={
                    'folder_id': folder.pk + 1}
            ) + f'?filename={self.image_name}'
            response = self.client.post(
                url,
                data=file_obj.read(),
                content_type='application/octet-stream',
                **{'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
            )
        from filer.admin.clipboardadmin import NO_FOLDER_ERROR
        self.assertContains(response, NO_FOLDER_ERROR, status_code=400)
        self.assertEqual(Image.objects.count(), 0)

    def test_filer_upload_permissions_error(self, extra_headers={}):
        self.client.logout()
        staff_user = User.objects.create_user(
            username='joe_new', password='x', email='joe@mata.com')
        staff_user.is_staff = True
        staff_user.save()
        staff_user.user_permissions.add(*Permission.objects.filter(codename="add_file"))
        self.client.login(username='joe_new', password='x')
        self.assertEqual(Image.objects.count(), 0)
        folder = Folder.objects.create(name='foo')
        with open(self.filename, 'rb') as fh:
            file_obj = django.core.files.File(fh)

            with SettingsOverride(filer_settings, FILER_ENABLE_PERMISSIONS=True):

                # give permissions over BAR
                FolderPermission.objects.create(
                    folder=folder,
                    user=staff_user,
                    type=FolderPermission.THIS,
                    can_edit=FolderPermission.DENY,
                    can_read=FolderPermission.ALLOW,
                    can_add_children=FolderPermission.DENY)
                url = reverse('admin:filer-ajax_upload',
                              kwargs={'folder_id': folder.pk})
                post_data = {
                    'Filename': self.image_name,
                    'Filedata': file_obj,
                    'jsessionid': self.client.session.session_key
                }
                response = self.client.post(url, post_data, **extra_headers)

        from filer.admin.clipboardadmin import NO_PERMISSIONS_FOR_FOLDER
        self.assertContains(response, NO_PERMISSIONS_FOR_FOLDER, status_code=403)
        self.assertEqual(Image.objects.count(), 0)

    def test_filer_ajax_upload_without_permissions_error(self, extra_headers={}):
        """User without add_file permission cannot upload"""
        self.client.logout()
        staff_user = User.objects.create_user(
            username='joe_new', password='x', email='joe@mata.com')
        staff_user.is_staff = True
        staff_user.save()
        self.client.login(username='joe_new', password='x')
        self.assertEqual(Image.objects.count(), 0)
        folder = Folder.objects.create(name='foo')
        with open(self.filename, 'rb') as fh:
            file_obj = django.core.files.File(fh)

            url = reverse(
                'admin:filer-ajax_upload',
                kwargs={
                    'folder_id': folder.pk}
            ) + f'?filename={self.image_name}'
            response = self.client.post(
                url,
                data=file_obj.read(),
                content_type='application/octet-stream',
                **{'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
            )

        from filer.admin.clipboardadmin import NO_PERMISSIONS

        self.assertContains(response, NO_PERMISSIONS, status_code=403)
        self.assertEqual(Image.objects.count(), 0)

    def test_filer_add_file_permissions(self, extra_headers={}):
        """Add_file permissions reflect in has_... methods of File and Folder classes"""
        self.client.logout()
        staff_user = User.objects.create_user(
            username='joe_new', password='x', email='joe@mata.com')
        staff_user.is_staff = True
        staff_user.save()
        self.client.login(username='joe_new', password='x')
        self.assertEqual(Image.objects.count(), 0)
        folder = Folder.objects.create(name='foo')

        file_data = django.core.files.base.ContentFile('some data')
        file_data.name = self.filename
        file = File.objects.create(
            owner=self.superuser,
            original_filename=self.filename,
            file=file_data,
            folder=folder
        )
        file.save()
        request = HttpRequest()
        request.user = staff_user

        self.assertEqual(folder.has_add_children_permission(request), False)
        self.assertEqual(file.has_add_children_permission(request), False)

    def test_filer_ajax_upload_permissions_error(self, extra_headers={}):
        self.client.logout()
        staff_user = User.objects.create_user(
            username='joe_new', password='x', email='joe@mata.com')
        staff_user.is_staff = True
        staff_user.save()
        staff_user.user_permissions.add(*Permission.objects.filter(codename="add_file"))
        self.client.login(username='joe_new', password='x')
        self.assertEqual(Image.objects.count(), 0)
        folder = Folder.objects.create(name='foo')
        with open(self.filename, 'rb') as fh:
            file_obj = django.core.files.File(fh)

            with SettingsOverride(filer_settings, FILER_ENABLE_PERMISSIONS=True):

                # give permissions over BAR
                FolderPermission.objects.create(
                    folder=folder,
                    user=staff_user,
                    type=FolderPermission.THIS,
                    can_edit=FolderPermission.DENY,
                    can_read=FolderPermission.ALLOW,
                    can_add_children=FolderPermission.DENY)
                url = reverse(
                    'admin:filer-ajax_upload',
                    kwargs={
                        'folder_id': folder.pk}
                ) + f'?filename={self.image_name}'
                response = self.client.post(
                    url,
                    data=file_obj.read(),
                    content_type='application/octet-stream',
                    **{'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
                )

        from filer.admin.clipboardadmin import NO_PERMISSIONS_FOR_FOLDER
        self.assertContains(response, NO_PERMISSIONS_FOR_FOLDER, status_code=403)
        self.assertEqual(Image.objects.count(), 0)

    def test_templatetag_file_icon_url(self):
        filename = os.path.join(settings.FILE_UPLOAD_TEMP_DIR, 'invalid.svg')
        with open(filename, 'wb') as fh:
            fh.write(b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg" height="0" width="0"><circle cx="0" cy="0" r="0" stroke="black" stroke-width="3" fill="red" /></svg>')
        with open(self.filename, 'rb') as fh:
            file_obj = django.core.files.File(fh, name=filename)
            image_obj = Image.objects.create(owner=self.superuser, original_filename=self.image_name, file=file_obj, mime_type='image/svg+xml')
            image_obj.save()
        url = file_icon_url(image_obj)
        self.assertEqual(url, '/static/filer/icons/file-unknown.svg')

    def test_templatetag_file_icon_url_is_html_escaped_only(self):
        # The URL ends up in a data attribute read via ``dataset``, so it must be
        # HTML-escaped, not JS-escaped (#1645)
        file_obj = File.objects.create(name='test.pdf')
        icon_url = 'https://cdn.example-test.de/a1621890-6d4b.svg?a=1&b="2"'
        template = Template('{% load filer_admin_tags %}<img data-icon-url="{% file_icon_url file %}">')
        with unittest.mock.patch(
            'filer.templatetags.filer_admin_tags.file_icon_context',
            return_value={'icon_url': icon_url},
        ):
            html = template.render(Context({'file': file_obj}))
        self.assertEqual(
            html,
            '<img data-icon-url="https://cdn.example-test.de/a1621890-6d4b.svg?a=1&amp;b=&quot;2&quot;">',
        )


class BulkOperationsMixin:
    def setUp(self):
        self.superuser = create_superuser()
        self.client.login(username='admin', password='secret')
        self.img = create_image()
        self.image_name = 'test_file.jpg'
        self.filename = os.path.join(settings.FILE_UPLOAD_TEMP_DIR,
                                 self.image_name)
        self.img.save(self.filename, 'JPEG')
        self.create_src_and_dst_folders()
        self.folder = Folder.objects.create(name="root folder", parent=None)
        self.sub_folder1 = Folder.objects.create(name="sub folder 1", parent=self.folder)
        self.sub_folder2 = Folder.objects.create(name="sub folder 2", parent=self.folder)
        self.image_obj = self.create_image(self.src_folder)
        self.create_file(self.folder)
        self.create_file(self.folder)
        self.create_image(self.folder)
        self.create_image(self.sub_folder1)
        self.create_file(self.sub_folder1)
        self.create_file(self.sub_folder1)
        self.create_image(self.sub_folder2)
        self.create_image(self.sub_folder2)

    def tearDown(self):
        self.client.logout()
        os.remove(self.filename)
        for f in File.objects.all():
            f.delete()
        for folder in Folder.objects.all():
            folder.delete()

    def create_src_and_dst_folders(self):
        self.src_folder = Folder(name="Src", parent=None)
        self.src_folder.save()
        self.dst_folder = Folder(name="Dst", parent=None)
        self.dst_folder.save()

    def create_image(self, folder, filename=None):
        filename = filename or 'test_image.jpg'
        with open(self.filename, 'rb') as fh:
            file_obj = django.core.files.File(fh, name=filename)
            image_obj = Image.objects.create(owner=self.superuser, original_filename=self.image_name, file=file_obj, folder=folder, mime_type='image/jpeg')
            image_obj.save()
        return image_obj

    def create_file(self, folder, filename=None):
        filename = filename or 'test_file.dat'
        file_data = django.core.files.base.ContentFile('some data')
        file_data.name = filename
        file_obj = File.objects.create(owner=self.superuser, original_filename=filename, file=file_data, folder=folder)
        file_obj.save()
        return file_obj


class FolderAndFileSortingMixin(BulkOperationsMixin):
    def setUp(self):
        self.superuser = create_superuser()
        self.client.login(username='admin', password='secret')
        self.img = create_image()
        self.folder_1 = Folder(name='Pictures', parent=None)
        self.folder_1.save()
        self.nested_folder_2 = Folder(name='Nested 2', parent=self.folder_1)
        self.nested_folder_1 = Folder(name='Nested 1', parent=self.folder_1)
        self.nested_folder_1.save()
        self.nested_folder_2.save()
        self.create_file(folder=self.folder_1, filename='background.jpg')
        self.create_file(folder=self.folder_1, filename='A_Testfile.jpg')
        self.create_file(folder=self.folder_1, filename='Another_Test.jpg')
        newspaper_file = self.create_file(folder=self.folder_1, filename='Newspaper.pdf')
        newspaper_file.name = 'Zeitung'
        newspaper_file.save()
        renamed_file = self.create_file(folder=self.folder_1, filename='last_when_sorting_by_filename.jpg')
        renamed_file.name = 'A cute dog'
        renamed_file.save()

    def tearDown(self):
        self.client.logout()
        for f in File.objects.all():
            f.delete()
        for folder in Folder.objects.all():
            folder.delete()


class FilerFolderAndFileSortingTests(FolderAndFileSortingMixin, TestCase):
    # Assert that the folders are correctly sorted
    def test_filer_folder_sorting(self):
        response = self.client.get(reverse('admin:filer-directory_listing', kwargs={
            'folder_id': self.folder_1.pk
        }))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['folder_children'].count(), 2)
        self.assertEqual(response.context['folder_children'][0].name, 'Nested 1')
        self.assertEqual(response.context['folder_children'][1].name, 'Nested 2')

    # Default sorting should be alphabetically
    def test_filer_directory_listing_default_sorting(self):
        response = self.client.get(reverse('admin:filer-directory_listing', kwargs={
            'folder_id': self.folder_1.pk
        }))
        self.assertEqual(response.status_code, 200)
        # when using the default sort, the folder_files are of type `list`,
        # so we assert the length.
        self.assertEqual(len(response.context['folder_files']), 5)

        expected_filenames = ['A cute dog', 'A_Testfile.jpg', 'Another_Test.jpg', 'background.jpg', 'Zeitung']
        for index, expected_filename in enumerate(expected_filenames):
            self.assertEqual(str(response.context['folder_files'][index]), expected_filename)

    # Now, all columns with empty name should be alphabetically sorted by their filename,
    # after that, at the end of the list, all files with and explicit name should appear;
    # however, since we ONLY sort by name, the order of items without name is not defined
    # by their filename but rather by their creation date.
    # So, the order is expected to be ordered as they are created in the setUp method.
    def test_filer_directory_listing_sorting_with_order_by_param(self):
        response = self.client.get(reverse('admin:filer-directory_listing', kwargs={
            'folder_id': self.folder_1.pk
        }), {'order_by': 'name'})
        self.assertEqual(response.status_code, 200)
        # when using the default sort, the folder_files are of type `list`,
        # so we assert the length.
        self.assertEqual(len(response.context['folder_files']), 5)

        expected_filenames = ['background.jpg', 'A_Testfile.jpg', 'Another_Test.jpg', 'A cute dog', 'Zeitung']
        for index, expected_filename in enumerate(expected_filenames):
            self.assertEqual(str(response.context['folder_files'][index]), expected_filename)

    # Finally, we can define a fallback column to pass into `order_by` so that files without
    # any name are still sorted by something (in this case, their original_filename).
    # This should yield the expected order as well, but NOT the exact same order as the default sorting,
    # since we sort by name FIRST and all items with the same value again by original_filename.
    def test_filer_directory_listing_sorting_with_multiple_order_by_params(self):
        response = self.client.get(reverse('admin:filer-directory_listing', kwargs={
            'folder_id': self.folder_1.pk
        }), {'order_by': 'name,original_filename'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['folder_files']), 5)

        expected_filenames = ['A_Testfile.jpg', 'Another_Test.jpg', 'background.jpg', 'A cute dog', 'Zeitung']
        for index, expected_filename in enumerate(expected_filenames):
            self.assertEqual(str(response.context['folder_files'][index]), expected_filename)


class FilerBulkOperationsTests(BulkOperationsMixin, TestCase):
    def test_move_files_and_folders_action(self):
        # TODO: Test recursive (files and folders tree) move

        self.assertEqual(self.src_folder.files.count(), 1)
        self.assertEqual(self.dst_folder.files.count(), 0)
        url = reverse('admin:filer-directory_listing', kwargs={
            'folder_id': self.src_folder.id,
        })
        response = self.client.post(url, {
            'action': 'move_files_and_folders',
            'post': 'yes',
            'destination': self.dst_folder.id,
            helpers.ACTION_CHECKBOX_NAME: 'file-%d' % (self.image_obj.id,),
        })
        self.assertEqual(self.src_folder.files.count(), 0)
        self.assertEqual(self.dst_folder.files.count(), 1)
        url = reverse('admin:filer-directory_listing', kwargs={
            'folder_id': self.dst_folder.id,
        })
        response = self.client.post(url, {  # noqa
            'action': 'move_files_and_folders',
            'post': 'yes',
            'destination': self.src_folder.id,
            helpers.ACTION_CHECKBOX_NAME: 'file-%d' % (self.image_obj.id,),
        })
        self.assertEqual(self.src_folder.files.count(), 1)
        self.assertEqual(self.dst_folder.files.count(), 0)

    def test_validate_no_duplicate_folders_on_move(self):
        """Create the following folder hierarchy:
        root
          |
          |--foo
          |   |-bar
          |
          |--bar

        and try to move the outer bar in foo. This has to fail since it would result
        in two folders with the same name and parent.
        """
        root = Folder.objects.create(name='root', owner=self.superuser)
        foo = Folder.objects.create(name='foo', parent=root, owner=self.superuser)
        bar = Folder.objects.create(name='bar', parent=root, owner=self.superuser)
        foos_bar = Folder.objects.create(name='bar', parent=foo, owner=self.superuser)  # noqa
        url = reverse('admin:filer-directory_listing', kwargs={
            'folder_id': root.pk,
        })
        response = self.client.post(url, {  # noqa
            'action': 'move_files_and_folders',
            'post': 'yes',
            'destination': foo.pk,
            helpers.ACTION_CHECKBOX_NAME: 'folder-%d' % (bar.pk,),
        })
        # refresh from db and validate that it hasn't been moved
        bar = Folder.objects.get(pk=bar.pk)
        self.assertEqual(bar.parent.pk, root.pk)

    # TODO: Delete/refactor, deprecated since clipboard is deprecated
    # def test_move_to_clipboard_action(self):
    #     # TODO: Test recursive (files and folders tree) move
    #
    #     self.assertEqual(self.src_folder.files.count(), 1)
    #     self.assertEqual(self.dst_folder.files.count(), 0)
    #     url = reverse('admin:filer-directory_listing', kwargs={
    #         'folder_id': self.src_folder.id,
    #     })
    #     response = self.client.post(url, {
    #         'action': 'move_to_clipboard',
    #         helpers.ACTION_CHECKBOX_NAME: 'file-%d' % (self.image_obj.id,),
    #     })
    #     self.assertEqual(self.src_folder.files.count(), 0)
    #     self.assertEqual(self.dst_folder.files.count(), 0)
    #     clipboard = Clipboard.objects.get(user=self.superuser)
    #     self.assertEqual(clipboard.files.count(), 1)
    #     tools.move_files_from_clipboard_to_folder(clipboard, self.src_folder)
    #     tools.discard_clipboard(clipboard)
    #     self.assertEqual(clipboard.files.count(), 0)
    #     self.assertEqual(self.src_folder.files.count(), 1)

    def test_files_set_public_action(self):
        self.image_obj.is_public = False
        self.image_obj.save()
        self.assertEqual(self.image_obj.is_public, False)
        url = reverse('admin:filer-directory_listing', kwargs={
            'folder_id': self.src_folder.id,
        })

        with SettingsOverride(filer_settings, FILER_ENABLE_PERMISSIONS=True):
            response = self.client.post(url, {  # noqa
                'action': 'files_set_public',
                helpers.ACTION_CHECKBOX_NAME: 'file-%d' % (self.image_obj.id,),
            })
            self.image_obj = Image.objects.get(id=self.image_obj.id)
            self.assertEqual(self.image_obj.is_public, True)

    def test_files_set_private_action(self):
        self.image_obj.is_public = True
        self.image_obj.save()
        self.assertEqual(self.image_obj.is_public, True)
        url = reverse('admin:filer-directory_listing', kwargs={
            'folder_id': self.src_folder.id,
        })

        with SettingsOverride(filer_settings, FILER_ENABLE_PERMISSIONS=True):
            response = self.client.post(url, {  # noqa
                'action': 'files_set_private',
                helpers.ACTION_CHECKBOX_NAME: 'file-%d' % (self.image_obj.id,),
            })
            self.image_obj = Image.objects.get(id=self.image_obj.id)
            self.assertEqual(self.image_obj.is_public, False)
            self.image_obj.is_public = True
            self.image_obj.save()

    def test_copy_files_and_folders_action(self):
        # TODO: Test recursive (files and folders tree) copy

        self.assertEqual(self.src_folder.files.count(), 1)
        self.assertEqual(self.dst_folder.files.count(), 0)
        self.assertEqual(self.image_obj.original_filename, 'test_file.jpg')
        url = reverse('admin:filer-directory_listing', kwargs={
            'folder_id': self.src_folder.id,
        })
        response = self.client.post(url, {
            'action': 'copy_files_and_folders',
            'post': 'yes',
            'suffix': 'test',
            'destination': self.dst_folder.id,
            helpers.ACTION_CHECKBOX_NAME: 'file-%d' % (self.image_obj.id,),
        })
        self.assertEqual(response.status_code, 302)

        # check if copying to the same folder gives 403
        response = self.client.post(url, {
            'action': 'copy_files_and_folders',
            'post': 'yes',
            'suffix': 'test',
            'destination': self.src_folder.id,
            helpers.ACTION_CHECKBOX_NAME: 'file-%d' % (self.image_obj.id,),
        })
        self.assertEqual(response.status_code, 403)

        self.assertEqual(self.src_folder.files.count(), 1)
        self.assertEqual(self.dst_folder.files.count(), 1)
        self.assertEqual(self.src_folder.files[0].id, self.image_obj.id)
        dst_image_obj = self.dst_folder.files[0]
        self.assertEqual(dst_image_obj.original_filename, 'test_filetest.jpg')

    def test_copy_folder_action(self):
        self.assertEqual(self.src_folder.files.count(), 1)
        self.assertEqual(self.dst_folder.files.count(), 0)
        self.assertEqual(self.dst_folder.children.count(), 0)
        self.assertEqual(self.image_obj.original_filename, 'test_file.jpg')
        url = reverse('admin:filer-directory_listing-root')
        response = self.client.post(url, {
            'action': 'copy_files_and_folders',
            'post': 'yes',
            'suffix': 'test',
            'destination': self.dst_folder.id,
            helpers.ACTION_CHECKBOX_NAME: 'folder-%d' % (self.src_folder.id,),
        })
        self.assertEqual(response.status_code, 302)

        self.assertEqual(self.src_folder.files.count(), 1)
        self.assertEqual(self.dst_folder.files.count(), 0)
        self.assertEqual(self.dst_folder.children.count(), 1)
        copied_dir = self.dst_folder.children.first()
        dst_image_obj = copied_dir.files[0]
        self.assertEqual(copied_dir.name, self.src_folder.name)
        self.assertEqual(copied_dir.files.count(), 1)
        self.assertEqual(dst_image_obj.original_filename, 'test_filetest.jpg')

    def _do_test_rename(self, url, new_name, file_obj=None, folder_obj=None):
        """
        Helper to submit rename form and check renaming result.
        'new_name' should be a plain string, no formatting supported.
        """
        if file_obj is not None:
            checkbox_name = f'file-{file_obj.id}'
            files = [file_obj]
        elif folder_obj is not None:
            checkbox_name = f'folder-{folder_obj.id}'
            # files inside this folder, non-recursive
            files = File.objects.filter(folder=folder_obj)
        else:
            raise ValueError('file_obj or folder_obj is required')

        response = self.client.post(url, {
            'action': 'rename_files',
            'post': 'yes',
            'rename_format': new_name,
            helpers.ACTION_CHECKBOX_NAME: checkbox_name,
        })
        self.assertEqual(response.status_code, 302)

        for f in files:
            f = f._meta.model.objects.get(pk=f.pk)
            self.assertEqual(f.name, new_name)

    def test_action_rename_files(self):
        url = reverse('admin:filer-directory_listing', kwargs={
            'folder_id': self.image_obj.folder.id,
        })
        self._do_test_rename(
            url=url, new_name='New Name', file_obj=self.image_obj)

    def test_action_rename_files_in_folder(self):
        self.assertEqual(
            File.objects.filter(folder=self.sub_folder2).count(), 2)

        url = reverse('admin:filer-directory_listing', kwargs={
            'folder_id': self.folder.id,
        })

        self._do_test_rename(
            url=url, new_name='New Name', folder_obj=self.sub_folder2)

    def test_rename_files_without_a_folder(self):
        url = reverse('admin:filer-directory_listing-unfiled_images')
        file_obj = self.create_file(folder=None)
        self._do_test_rename(url=url, new_name='New Name',
                             file_obj=file_obj)


class FilerDeleteOperationTests(BulkOperationsMixin, TestCase):
    def test_delete_files_or_folders_action(self):
        self.assertNotEqual(File.objects.count(), 0)
        self.assertNotEqual(Image.objects.count(), 0)
        self.assertNotEqual(Folder.objects.count(), 0)
        url = reverse('admin:filer-directory_listing-root')
        folders = []
        for folder in FolderRoot().children.all():
            folders.append('folder-%d' % (folder.id,))
        # this returns the confirmation for the admin action
        response = self.client.post(url, {
            'action': 'delete_files_or_folders',
            'post': 'no',
            helpers.ACTION_CHECKBOX_NAME: folders,
        })
        # this does the actual deleting
        response = self.client.post(url, {  # noqa
            'action': 'delete_files_or_folders',
            'post': 'yes',
            helpers.ACTION_CHECKBOX_NAME: folders,
        })
        self.assertEqual(File.objects.count(), 0)
        self.assertEqual(Folder.objects.count(), 0)

    def test_delete_files_or_folders_action_with_mixed_types(self):
        # add more files/images so we can test the polymorphic queryset with multiple types
        self.create_file(folder=self.src_folder)
        self.create_image(folder=self.src_folder)
        self.create_file(folder=self.src_folder)
        self.create_image(folder=self.src_folder)

        self.assertNotEqual(File.objects.count(), 0)
        self.assertNotEqual(Image.objects.count(), 0)
        url = reverse('admin:filer-directory_listing', args=(self.folder.id,))
        folders = []
        for f in File.objects.filter(folder=self.folder):
            folders.append('file-%d' % (f.id,))
        folders.append('folder-%d' % self.sub_folder1.id)
        response = self.client.post(url, {  # noqa
            'action': 'delete_files_or_folders',
            'post': 'yes',
            helpers.ACTION_CHECKBOX_NAME: folders,
        })
        self.assertEqual(File.objects.filter(folder__in=[self.folder.id, self.sub_folder1.id]).count(), 0)

    def test_delete_folders_action_logs_folders(self):
        url = reverse('admin:filer-directory_listing', args=(self.folder.id,))
        self.client.post(url, {
            'action': 'delete_files_or_folders',
            'post': 'yes',
            helpers.ACTION_CHECKBOX_NAME: ['folder-%d' % self.sub_folder1.id],
        })

        # Selected folders must be logged, not only their files.
        self.assertTrue(LogEntry.objects.filter(
            action_flag=DELETION,
            content_type__model='folder',
            object_id=str(self.sub_folder1.id),
        ).exists())


class FilerResizeOperationTests(BulkOperationsMixin, TestCase):
    # TODO: Test recursive (files and folders tree) processing.
    # The image object we test on has resolution of 800x600 with
    # subject location at (100, 200).
    def _test_resize_image(self, crop,
                           target_width, target_height,
                           expected_width, expected_height,
                           expected_subj_x, expected_subj_y):
        image_obj = self.create_image(self.src_folder)
        self.assertEqual(image_obj.width, 800)
        self.assertEqual(image_obj.height, 600)
        image_obj.subject_location = '100,200'
        image_obj.save()
        url = reverse('admin:filer-directory_listing', kwargs={
            'folder_id': self.src_folder.id,
        })
        response = self.client.post(url, {
            'action': 'resize_images',
            'post': 'yes',
            'width': target_width,
            'height': target_height,
            'crop': crop,
            'upscale': False,
            helpers.ACTION_CHECKBOX_NAME: 'file-%d' % (image_obj.id,),
        })
        self.assertEqual(response.status_code, 302)
        image_obj = Image.objects.get(id=image_obj.id)
        self.assertEqual(image_obj.width, expected_width)
        self.assertEqual(image_obj.height, expected_height)
        self.assertEqual(
            normalize_subject_location(image_obj.subject_location),
            (expected_subj_x, expected_subj_y))

    def test_resize_images_no_custom_processors(self):
        """Test bulk image resize action without custom template processors"""
        for thumbnail_processor in (
                'easy_thumbnails.processors.scale_and_crop',
                'filer.thumbnail_processors.scale_and_crop_with_subject_location'):
            with SettingsOverride(settings,
                                  THUMBNAIL_PROCESSORS=(
                                      'easy_thumbnails.processors.colorspace',
                                      'easy_thumbnails.processors.autocrop',
                                      thumbnail_processor,
                                      'easy_thumbnails.processors.filters',
                                  )):
                # without crop
                self._test_resize_image(
                    crop=False,
                    target_width=400, target_height=60,
                    expected_width=80, expected_height=60,   # height scale (0.1) is used
                    expected_subj_x=10, expected_subj_y=20,  # scale * original position
                )
                self._test_resize_image(
                    crop=False,
                    target_width=40, target_height=300,
                    expected_width=40, expected_height=30,   # width scale (0.05) is used
                    expected_subj_x=5, expected_subj_y=10,   # scale * original position
                )

                # with crop
                self._test_resize_image(
                    crop=True,
                    target_width=40, target_height=300,
                    expected_width=40, expected_height=300,
                    expected_subj_x=20, expected_subj_y=150,  # at the center
                )

    def _create_read_only_user(self):
        """Create a staff user who may read but not edit Src."""
        staff_user = User.objects.create_user(username='joe', password='x', is_staff=True)
        staff_user.user_permissions.add(*Permission.objects.filter(
            content_type__app_label='filer',
        ))
        FolderPermission.objects.create(
            folder=self.src_folder,
            user=staff_user,
            type=FolderPermission.ALL,
            can_read=FolderPermission.ALLOW,
            can_edit=FolderPermission.DENY,
            can_add_children=FolderPermission.DENY,
        )
        # Folder permissions are cached by user pk, which the next test reuses.
        clear_folder_permission_cache(staff_user)
        self.addCleanup(clear_folder_permission_cache, staff_user)
        return staff_user

    def _resize_as_read_only_user(self, url, selection, staff_user=None):
        """Post the resize action as a staff user who may read but not edit Src."""
        if staff_user is None:
            self._create_read_only_user()
        self.client.logout()
        self.client.login(username='joe', password='x')
        with SettingsOverride(filer_settings, FILER_ENABLE_PERMISSIONS=True):
            return self.client.post(url, {
                'action': 'resize_images',
                'post': 'yes',
                'width': 50,
                'height': 50,
                'crop': False,
                'upscale': False,
                helpers.ACTION_CHECKBOX_NAME: selection,
            })

    def test_resize_selected_file_requires_edit_permission(self):
        url = reverse('admin:filer-directory_listing', kwargs={'folder_id': self.src_folder.pk})
        response = self._resize_as_read_only_user(url, 'file-%d' % self.image_obj.pk)
        self.assertEqual(response.status_code, 403)
        self.image_obj.refresh_from_db()
        self.assertEqual((self.image_obj.width, self.image_obj.height), (800, 600))

    def test_resize_selected_folder_requires_edit_permission(self):
        # Images inside a selected folder are overwritten in place, so read
        # permission on the folder tree is not enough.
        nested = Folder.objects.create(name='nested', parent=self.src_folder)
        nested_image = self.create_image(nested)
        url = reverse('admin:filer-directory_listing-root')
        response = self._resize_as_read_only_user(url, 'folder-%d' % self.src_folder.pk)
        self.assertEqual(response.status_code, 403)
        for image in (self.image_obj, nested_image):
            image.refresh_from_db()
            self.assertEqual((image.width, image.height), (800, 600))

    def _own_image_next_to_foreign_file(self):
        # The user may edit their own image, but neither Src nor the other file.
        staff_user = self._create_read_only_user()
        self.image_obj.owner = staff_user
        self.image_obj.save()
        other_file = self.create_file(self.src_folder)
        return staff_user, other_file

    def test_resize_selected_folder_ignores_edit_permission_of_other_files(self):
        # Only images are overwritten: a non-image file the user cannot edit
        # (and the folder itself) must not block resizing editable images.
        staff_user, other_file = self._own_image_next_to_foreign_file()
        url = reverse('admin:filer-directory_listing-root')
        response = self._resize_as_read_only_user(url, 'folder-%d' % self.src_folder.pk, staff_user)
        self.assertEqual(response.status_code, 302)
        self.image_obj.refresh_from_db()
        self.assertEqual(self.image_obj.width, 50)

    def test_resize_selected_files_ignores_edit_permission_of_other_files(self):
        staff_user, other_file = self._own_image_next_to_foreign_file()
        url = reverse('admin:filer-directory_listing', kwargs={'folder_id': self.src_folder.pk})
        selection = ['file-%d' % self.image_obj.pk, 'file-%d' % other_file.pk]
        response = self._resize_as_read_only_user(url, selection, staff_user)
        self.assertEqual(response.status_code, 302)
        self.image_obj.refresh_from_db()
        self.assertEqual(self.image_obj.width, 50)

    def test_resize_selected_folder_requires_edit_permission_on_every_image(self):
        # One image the user cannot edit still blocks the whole action.
        staff_user, other_file = self._own_image_next_to_foreign_file()
        foreign_image = self.create_image(self.src_folder)
        url = reverse('admin:filer-directory_listing-root')
        response = self._resize_as_read_only_user(url, 'folder-%d' % self.src_folder.pk, staff_user)
        self.assertEqual(response.status_code, 403)
        for image in (self.image_obj, foreign_image):
            image.refresh_from_db()
            self.assertEqual((image.width, image.height), (800, 600))


class FolderChangeViewParentTests(TestCase):
    """The folder change view must not move the folder to a posted ``parent_id``."""

    def setUp(self):
        self.user = User.objects.create_user(username='joe', password='x', is_staff=True)
        self.user.user_permissions.add(*Permission.objects.filter(content_type__app_label='filer'))
        other = User.objects.create_user(username='other', password='x')
        self.folder = Folder.objects.create(name='mine', owner=self.user)
        self.child = Folder.objects.create(name='child', owner=self.user, parent=self.folder)
        self.secret = Folder.objects.create(name='secret', owner=other)
        Folder.objects.create(name='mine', owner=other, parent=self.secret)
        clear_folder_permission_cache(self.user)
        self.addCleanup(clear_folder_permission_cache, self.user)
        self.client.login(username='joe', password='x')

    def _change(self, parent, in_query, name='mine'):
        url = reverse('admin:filer_folder_change', args=(self.folder.pk,))
        data = {'name': name, 'owner': self.user.pk}
        if in_query:
            url += '?parent_id=%d' % parent.pk
        else:
            data['parent_id'] = parent.pk
        with SettingsOverride(filer_settings, FILER_ENABLE_PERMISSIONS=True):
            return self.client.post(url, data)

    def test_parent_id_does_not_move_folder(self):
        for parent in (self.secret, self.child):
            for in_query in (True, False):
                with self.subTest(parent=parent.name, in_query=in_query):
                    response = self._change(parent, in_query, name='renamed')
                    self.assertEqual(response.status_code, 302)
                    self.folder.refresh_from_db()
                    self.assertIsNone(self.folder.parent_id)
                    self.assertEqual(self.folder.name, 'renamed')

    def test_parent_id_does_not_skip_name_validation(self):
        Folder.objects.create(name='taken')
        response = self._change(self.secret, in_query=True, name='taken')
        self.assertContains(response, 'Folder with this name already exists.')
        self.folder.refresh_from_db()
        self.assertEqual(self.folder.name, 'mine')


class FolderAdminSaveFormParentTests(TestCase):
    """
    ``FolderAdmin.save_form`` places a new folder below ``parent_id`` only if the user may add children there.

    The admin add view itself is disabled (``has_add_permission`` is always false), so ``save_form`` is
    called directly.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='joe', password='x', is_staff=True)
        self.user.user_permissions.add(*Permission.objects.filter(content_type__app_label='filer'))
        other = User.objects.create_user(username='other', password='x')
        self.folder = Folder.objects.create(name='mine', owner=self.user)
        self.secret = Folder.objects.create(name='secret', owner=other)
        clear_folder_permission_cache(self.user)
        self.addCleanup(clear_folder_permission_cache, self.user)
        self.folder_admin = FolderAdmin(Folder, admin.site)

    def _save_form(self, parent_id, in_query):
        url = reverse('admin:filer_folder_add')
        data = {'name': 'new'}
        if in_query:
            url += '?parent_id=%s' % parent_id
        else:
            data['parent_id'] = parent_id
        request = RequestFactory().post(url, data)
        request.user = self.user
        form = self.folder_admin.get_form(request)(request.POST)
        self.assertTrue(form.is_valid())
        with SettingsOverride(filer_settings, FILER_ENABLE_PERMISSIONS=True):
            return self.folder_admin.save_form(request, form, change=False)

    def test_add_view_is_forbidden(self):
        self.client.login(username='joe', password='x')
        response = self.client.post(
            reverse('admin:filer_folder_add'), {'name': 'new', 'parent_id': self.folder.pk}
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Folder.objects.filter(name='new').exists())

    def test_parent_id_places_new_folder(self):
        for in_query in (True, False):
            with self.subTest(in_query=in_query):
                folder = self._save_form(self.folder.pk, in_query)
                self.assertIsNone(folder.pk)
                self.assertEqual(folder.parent, self.folder)

    def test_parent_without_add_children_permission_is_rejected(self):
        for in_query in (True, False):
            with self.subTest(in_query=in_query):
                with self.assertRaises(PermissionDenied):
                    self._save_form(self.secret.pk, in_query)

    def test_invalid_parent_id_is_rejected(self):
        missing = Folder.objects.order_by('-pk').first().pk + 1
        for parent_id in (missing, 'abc'):
            for in_query in (True, False):
                with self.subTest(parent_id=parent_id, in_query=in_query):
                    with self.assertRaises(PermissionDenied):
                        self._save_form(parent_id, in_query)


class PermissionAdminTest(TestCase):
    def setUp(self):
        self.superuser = create_superuser()
        self.client.login(username='admin', password='secret')

    def tearDown(self):
        self.client.logout()

    def test_render_add_view(self):
        """
        Really stupid and simple test to see if the add Permission view can be rendered
        """
        response = self.client.get(reverse('admin:filer_folderpermission_add'))
        self.assertEqual(response.status_code, 200)


class FolderListingTest(TestCase):

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        superuser = create_superuser()
        self.staff_user = User.objects.create_user(
            username='joe', password='x', email='joe@mata.com')
        self.staff_user.is_staff = True
        self.staff_user.save()
        perms = Permission.objects.filter(codename__in=["view_folder", "add_file", "add_folder", "can_use_directory_listing"])
        self.staff_user.user_permissions.add(*perms)
        self.parent = Folder.objects.create(name='bar', parent=None, owner=superuser)

        self.foo_folder = Folder.objects.create(name='foo', parent=self.parent, owner=self.staff_user)
        self.bar_folder = Folder.objects.create(name='bar', parent=self.parent, owner=superuser)
        self.baz_folder = Folder.objects.create(name='baz', parent=self.parent, owner=superuser)

        file_data = django.core.files.base.ContentFile('some data')
        file_data.name = 'spam'
        self.spam_file = File.objects.create(
            owner=superuser, original_filename='spam',
            file=file_data, folder=self.parent)
        self.client.login(username='joe', password='x')

    def test_with_without_permissions(self):
        staff_user_wo_permissions = User.objects.create_user(
            username='joemata', password='x', email='joe@mata.com')
        staff_user_wo_permissions.is_staff = True
        staff_user_wo_permissions.save()
        self.client.login(username='joemata', password='x')
        with SettingsOverride(filer_settings, FILER_ENABLE_PERMISSIONS=False):
            response = self.client.get(
                reverse('admin:filer-directory_listing',
                        kwargs={'folder_id': self.parent.id}))
        self.assertIsInstance(response, HttpResponseForbidden)

    def test_with_permissions_disabled(self):
        with SettingsOverride(filer_settings, FILER_ENABLE_PERMISSIONS=False):
            response = self.client.get(
                reverse('admin:filer-directory_listing',
                        kwargs={'folder_id': self.parent.id}))
            item_list = response.context['paginated_items'].object_list
            # user sees all items: FOO, BAR, BAZ, SAMP
            self.assertEqual(
                {folder.pk for folder in item_list},
                {self.foo_folder.pk, self.bar_folder.pk, self.baz_folder.pk, self.spam_file.pk}
            )

    def test_folder_ownership(self):
        with SettingsOverride(filer_settings, FILER_ENABLE_PERMISSIONS=True):
            # Owned descendants remain reachable from the root without
            # disclosing the name of their unreadable parent.
            response = self.client.get(
                reverse('admin:filer-directory_listing-root'))
            item_list = response.context['paginated_items'].object_list
            # user sees only 1 folder : FOO
            # he doesn't see BAR, BAZ and SPAM because he doesn't own them
            # and no permission has been given
            self.assertEqual(
                {folder.pk for folder in item_list},
                {self.foo_folder.pk})

    def test_with_permission_given_to_folder(self):
        with SettingsOverride(filer_settings, FILER_ENABLE_PERMISSIONS=True):
            # give permissions over BAR
            FolderPermission.objects.create(
                folder=self.bar_folder,
                user=self.staff_user,
                type=FolderPermission.THIS,
                can_edit=FolderPermission.ALLOW,
                can_read=FolderPermission.ALLOW,
                can_add_children=FolderPermission.ALLOW)
            response = self.client.get(
                reverse('admin:filer-directory_listing-root'))
            item_list = response.context['paginated_items'].object_list
            # user sees 2 folder : FOO, BAR
            self.assertEqual(
                {folder.pk for folder in item_list},
                {self.foo_folder.pk, self.bar_folder.pk})

    def test_with_permission_given_to_parent_folder(self):
        with SettingsOverride(filer_settings, FILER_ENABLE_PERMISSIONS=True):
            FolderPermission.objects.create(
                folder=self.parent,
                user=self.staff_user,
                type=FolderPermission.CHILDREN,
                can_edit=FolderPermission.ALLOW,
                can_read=FolderPermission.ALLOW,
                can_add_children=FolderPermission.ALLOW)
            from filer.cache import clear_folder_permission_cache
            clear_folder_permission_cache(self.staff_user)
            response = self.client.get(
                reverse('admin:filer-directory_listing',
                        kwargs={'folder_id': self.parent.id}))
            item_list = response.context['paginated_items'].object_list
            # user sees all items because he has permissions on the parent folder
            self.assertEqual(
                {folder.pk for folder in item_list},
                {self.foo_folder.pk, self.bar_folder.pk, self.baz_folder.pk, self.spam_file.pk}
            )

    def test_search_against_owner(self):
        url = reverse('admin:filer-directory_listing',
                      kwargs={'folder_id': self.parent.id})

        response = self.client.get(url, {'q': 'joe'})
        item_list = response.context['paginated_items'].object_list
        self.assertEqual(len(item_list), 1)

        response = self.client.get(url, {'q': 'admin'})
        item_list = response.context['paginated_items'].object_list
        self.assertEqual(len(item_list), 4)

    def test_owner_search_fields(self):
        folderadmin = FolderAdmin(Folder, admin.site)
        self.assertEqual(folderadmin.owner_search_fields, ['username', 'first_name', 'last_name', 'email'])

        folder_qs = folderadmin.filter_folder(Folder.objects.all(), ['joe@mata.com'])
        self.assertEqual(len(folder_qs), 1)

        class DontSearchOwnerEmailFolderAdmin(FolderAdmin):
            owner_search_fields = ['username', 'first_name', 'last_name']

        folderadmin = DontSearchOwnerEmailFolderAdmin(Folder, admin.site)

        folder_qs = folderadmin.filter_folder(Folder.objects.all(), ['joe@mata.com'])
        self.assertEqual(len(folder_qs), 0)

    def test_search_special_characters(self):
        """
        Regression test for https://github.com/divio/django-filer/pull/945.
        Because of a wrong unquoting function being used, searches with
        some "_XX" sequences got unquoted as unicode characters.
        For example, "_ec" gets unquoted as u'ì'.
        """
        url = reverse('admin:filer-directory_listing',
                      kwargs={'folder_id': self.parent.id})

        # Create a file with a problematic filename
        problematic_file = django.core.files.base.ContentFile('some data')
        filename = 'christopher_eccleston'
        problematic_file.name = filename
        self.spam_file = File.objects.create(
            owner=self.staff_user, original_filename=filename,
            file=problematic_file, folder=self.parent)

        # Valid search for the filename, should have one result
        response = self.client.get(url, {'q': filename})
        item_list = response.context['paginated_items'].object_list
        self.assertEqual(len(item_list), 1)


class FilerAdminContextTests(TestCase, BulkOperationsMixin):
    def setUp(self):
        BulkOperationsMixin.setUp(self)
        self.client.login(username='admin', password='secret')

    def tearDown(self):
        self.client.logout()

    def test_pick_mode_folder_delete(self):
        folder = Folder.objects.create(name='foo')
        base_url = reverse('admin:filer_folder_delete', args=[folder.id])
        pick_url = base_url + '?_pick=file&_popup=1'

        response = self.client.get(pick_url)
        self.assertEqual(response.status_code, 200)

        response = self.client.post(pick_url, data={'_popup': '1', 'post': 'yes'})
        self.assertRedirects(
            response=response,
            expected_url=reverse(
                'admin:filer-directory_listing-root'
            ) + '?_pick=file&_popup=1'
        )

    def test_regular_mode_folder_delete(self):
        folder = Folder.objects.create(name='foo')
        base_url = reverse('admin:filer_folder_delete', args=[folder.id])

        response = self.client.get(base_url)
        self.assertEqual(response.status_code, 200)

        response = self.client.post(base_url, data={'post': 'yes'})
        self.assertRedirects(
            response=response,
            expected_url=reverse(
                'admin:filer-directory_listing-root'
            )
        )

    def test_pick_mode_folder_with_parent_delete(self):
        parent_folder = Folder.objects.create(name='parent')
        folder = Folder.objects.create(name='foo', parent=parent_folder)
        base_url = reverse('admin:filer_folder_delete', args=[folder.id])
        pick_url = base_url + '?_pick=file&_popup=1'

        response = self.client.get(pick_url)
        self.assertEqual(response.status_code, 200)

        response = self.client.post(pick_url, data={'_popup': '1', 'post': 'yes'})
        self.assertRedirects(
            response=response,
            expected_url=reverse(
                'admin:filer-directory_listing',
                args=[parent_folder.id]
            ) + '?_pick=file&_popup=1'
        )

    def test_regular_mode_folder_with_parent_delete(self):
        parent_folder = Folder.objects.create(name='parent')
        folder = Folder.objects.create(name='foo', parent=parent_folder)
        base_url = reverse('admin:filer_folder_delete', args=[folder.id])

        response = self.client.get(base_url)
        self.assertEqual(response.status_code, 200)

        response = self.client.post(base_url, data={'post': 'yes'})
        self.assertRedirects(
            response=response,
            expected_url=reverse(
                'admin:filer-directory_listing',
                args=[parent_folder.id]
            )
        )

    def test_pick_mode_image_delete(self):
        image = self.create_image(folder=None)
        base_url = image.get_admin_delete_url()
        pick_url = base_url + '?_pick=file&_popup=1'

        response = self.client.get(pick_url)
        self.assertEqual(response.status_code, 200)

        response = self.client.post(pick_url, data={
            '_popup': '1', 'post': 'yes'})
        self.assertRedirects(
            response=response,
            expected_url=reverse(
                'admin:filer-directory_listing-unfiled_images'''
            ) + '?_pick=file&_popup=1'
        )

    def test_regular_mode_image_delete(self):
        image = self.create_image(folder=None)
        base_url = image.get_admin_delete_url()

        response = self.client.get(base_url)
        self.assertEqual(response.status_code, 200)

        response = self.client.post(base_url, data={'post': 'yes'})
        self.assertRedirects(
            response=response,
            expected_url=reverse(
                'admin:filer-directory_listing-unfiled_images')
        )

    def test_pick_mode_image_with_folder_delete(self):
        parent_folder = Folder.objects.create(name='parent')
        image = self.create_image(folder=parent_folder)
        base_url = image.get_admin_delete_url()
        pick_url = base_url + '?_pick=file&_popup=1'

        response = self.client.get(pick_url)
        self.assertEqual(response.status_code, 200)

        response = self.client.post(pick_url,
                                    data={'_popup': '1', 'post': 'yes'})
        self.assertRedirects(
            response=response,
            expected_url=reverse(
                'admin:filer-directory_listing',
                args=[parent_folder.id]
            ) + '?_pick=file&_popup=1'
        )

    def test_regular_mode_image_with_folder_delete(self):
        parent_folder = Folder.objects.create(name='parent')
        image = self.create_image(folder=parent_folder)
        base_url = image.get_admin_delete_url()

        response = self.client.get(base_url)
        self.assertEqual(response.status_code, 200)

        response = self.client.post(base_url, data={'post': 'yes'})
        self.assertRedirects(
            response=response,
            expected_url=reverse(
                'admin:filer-directory_listing',
                args=[parent_folder.id]
            )
        )

    def test_pick_mode_image_save(self):
        image = self.create_image(folder=None)
        base_url = image.get_admin_change_url()
        pick_url = base_url + '?_pick=file&_popup=1'

        response = self.client.get(pick_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<input type="hidden" name="_pick" value="file"')
        self.assertContains(response, '<input type="hidden" name="_popup" value="1"')
        data = {'_popup': '1'}
        data.update(model_to_dict(image, all=True))
        # Django 2.2
        # To catch usage mistakes, the test Client and django.utils.http.urlencode()
        # now raise TypeError if None is passed as a value to encode because None can’t
        # be encoded in GET and POST data. Either pass an empty string or omit the value.
        data = {k: v if v is not None else '' for k, v in data.items()}

        response = self.client.post(pick_url, data=data)
        self.assertRedirects(
            response=response,
            expected_url=reverse(
                'admin:filer-directory_listing-unfiled_images'
            ) + '?_pick=file&_popup=1'
        )

    def test_regular_mode_image_save(self):
        image = self.create_image(folder=None)
        base_url = image.get_admin_change_url()

        response = self.client.get(base_url)
        self.assertEqual(response.status_code, 200)
        data = model_to_dict(image, all=True)
        data = {k: v if v is not None else '' for k, v in data.items()}
        response = self.client.post(base_url, data=data)
        self.assertRedirects(
            response=response,
            expected_url=reverse(
                'admin:filer-directory_listing-unfiled_images'
            )
        )

    def test_image_subject_location(self):
        def do_test_image_subject_location(subject_location=None,
                                           should_succeed=True):
            # image is 800x600
            image = self.create_image(folder=None)
            base_url = image.get_admin_change_url()
            data = model_to_dict(image, all=True)
            data = {k: v if v is not None else '' for k, v in data.items()}

            if subject_location is not None:
                data.update(dict(subject_location=subject_location))

            response = self.client.post(base_url, data=data)
            saved_image = Image.objects.get(pk=image.pk)
            if should_succeed:
                self.assertRedirects(
                    response=response,
                    expected_url=reverse(
                        'admin:filer-directory_listing-unfiled_images'))
                self.assertEqual(saved_image.subject_location,
                                 subject_location)
            else:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(saved_image.subject_location,
                                 image.subject_location)

        for subject_location in '', '10,10', '800,0', '0,600', '800,600':
            do_test_image_subject_location(subject_location=subject_location)

        for subject_location in '-1,1', '801,0', '801,601':
            do_test_image_subject_location(subject_location=subject_location,
                                           should_succeed=False)

    def test_pick_mode_image_with_folder_save(self):
        parent_folder = Folder.objects.create(name='parent')
        image = self.create_image(folder=parent_folder)
        base_url = image.get_admin_change_url()
        pick_url = base_url + '?_pick=file&_popup=1'

        response = self.client.get(pick_url)
        self.assertEqual(response.status_code, 200)

        response.render()
        self.assertContains(response,
                            '<input type="hidden" name="_pick" value="file"')
        self.assertContains(response,
                            '<input type="hidden" name="_popup" value="1"')
        data = {'_popup': '1'}
        data.update(model_to_dict(image, all=True))
        data = {k: v if v is not None else '' for k, v in data.items()}
        response = self.client.post(pick_url, data=data)
        self.assertRedirects(
            response=response,
            expected_url=reverse(
                'admin:filer-directory_listing',
                args=[parent_folder.id]
            ) + '?_pick=file&_popup=1'
        )

    def test_regular_mode_image_with_folder_save(self):
        parent_folder = Folder.objects.create(name='parent')
        image = self.create_image(folder=parent_folder)
        base_url = image.get_admin_change_url()

        response = self.client.get(base_url)
        self.assertEqual(response.status_code, 200)

        data = model_to_dict(image, all=True)
        data = {k: v if v is not None else '' for k, v in data.items()}

        response = self.client.post(base_url, data)
        self.assertRedirects(
            response=response,
            expected_url=reverse(
                'admin:filer-directory_listing',
                args=[parent_folder.id]
            )
        )

    def test_edit_from_widget_mode_save(self):
        parent_folder = Folder.objects.create(name='parent')
        image = self.create_image(folder=parent_folder)
        base_url = image.get_admin_change_url()
        edit_popup_url = base_url + '?_edit_from_widget=1&_popup=1'

        response = self.client.get(edit_popup_url)
        self.assertEqual(response.status_code, 200)
        response.render()
        self.assertContains(response,
                            '<input type="hidden" name="_popup" value="1"')
        self.assertContains(response,
                            '<input type="hidden" name="_edit_from_widget" value="1"')

        data = {'_popup': '1', '_edit_from_widget': '1'}
        data.update(model_to_dict(image, all=True))
        data = {k: v if v is not None else '' for k, v in data.items()}

        response = self.client.post(edit_popup_url, data=data)
        self.assertEqual(response.status_code, 200)
        self.assertIn('media', response.context_data)
        response.render()
        self.assertContains(response, 'popup_response.js')

    def test_pick_mode_folder_save(self):
        folder = Folder.objects.create(name='foo')
        base_url = reverse('admin:filer_folder_change', args=[folder.id])
        pick_url = base_url + '?_pick=file&_popup=1'

        response = self.client.get(pick_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response,
                            '<input type="hidden" name="_pick" value="file"')
        self.assertContains(response,
                            '<input type="hidden" name="_popup" value="1"')
        data = {
            '_popup': '1',
            'name': 'foobar',
        }
        response = self.client.post(pick_url, data=data)
        if response.status_code == 200:
            from pprint import pprint
            pprint(response.content)
        self.assertRedirects(
            response=response,
            expected_url=reverse(
                'admin:filer-directory_listing-root'
            ) + '?_pick=file&_popup=1'
        )

    def test_regular_mode_folder_save(self):
        folder = Folder.objects.create(name='foo')
        base_url = reverse('admin:filer_folder_change', args=[folder.id])

        response = self.client.get(base_url)
        self.assertEqual(response.status_code, 200)
        data = {
            'name': 'foobar',
        }
        response = self.client.post(base_url, data=data)
        if response.status_code == 200:
            from pprint import pprint
            pprint(response.content)
        self.assertRedirects(
            response=response,
            expected_url=reverse(
                'admin:filer-directory_listing-root'
            )
        )

    def test_pick_mode_folder_with_parent_save(self):
        parent_folder = Folder.objects.create(name='parent')
        folder = Folder.objects.create(name='foo', parent=parent_folder)
        base_url = reverse('admin:filer_folder_change', args=[folder.id])
        pick_url = base_url + '?_pick=file&_popup=1'

        response = self.client.get(pick_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response,
                            '<input type="hidden" name="_pick" value="file"')
        self.assertContains(response,
                            '<input type="hidden" name="_popup" value="1"')
        data = {
            '_popup': '1',
            'name': 'foobar',
        }
        response = self.client.post(pick_url, data=data)
        self.assertRedirects(
            response=response,
            expected_url=reverse(
                'admin:filer-directory_listing',
                args=[parent_folder.id]
            ) + '?_pick=file&_popup=1'
        )

    def test_regular_mode_folder_with_parent_save(self):
        parent_folder = Folder.objects.create(name='parent')
        folder = Folder.objects.create(name='foo', parent=parent_folder)
        base_url = reverse('admin:filer_folder_change', args=[folder.id])

        response = self.client.get(base_url)
        self.assertEqual(response.status_code, 200)

        data = {
            'name': 'foobar',
        }
        response = self.client.post(base_url, data=data)
        self.assertRedirects(
            response=response,
            expected_url=reverse(
                'admin:filer-directory_listing',
                args=[parent_folder.id]
            )
        )


class PolymorphicDeleteViewTests(BulkOperationsMixin, TestCase):
    def test_can_delete_mixed_file_and_image_items(self):
        """
        we need to use a patched version of the get_deleted_objects so it works
        with polymorphic models.
        see filer.admin.patched.admin_utils.get_deleted_objects
        """
        folder = Folder.objects.create(name='a folder with files and images inside')
        self.create_image(folder=folder, filename="i-am-a-image.jpg")
        self.create_file(folder=folder, filename="i-am-a-file.bin")
        self.assertEqual(Folder.objects.filter(id=folder.id).count(), 1)

        response = self.client.get(folder.get_admin_delete_url())
        self.assertEqual(response.status_code, 200)

        response = self.client.post(
            folder.get_admin_delete_url(),
            {
                'post': 'yes',
            }
        )
        self.assertRedirects(
            response=response,
            expected_url=reverse(
                'admin:filer-directory_listing-root'
            )
        )
        self.assertEqual(Folder.objects.filter(id=folder.id).count(), 0)


class AdminToolsTests(TestCase):

    def setUp(self):
        self.superuser = create_superuser()
        self.client.login(username='admin', password='secret')

    def tearDown(self):
        self.client.logout()

    def test_admin_url_params(self):
        request_factory = RequestFactory()
        request = request_factory.get('/')
        self.assertDictEqual(tools.admin_url_params(request), {})
        request = request_factory.get('/', {'_popup': '1', '_pick': 'file', '_edit_from_widget': '1'})
        self.assertDictEqual(tools.admin_url_params(request, {'extra_param': 42}), {
            '_popup': '1',
            '_pick': 'file',
            '_edit_from_widget': '1',
            'extra_param': 42,
        })
        request = request_factory.get('/', {'_pick': 'bad_type'})
        self.assertDictEqual(tools.admin_url_params(request), {})


class FileIconContextTests(TestCase):
    def test_image_icon_with_size(self):
        """
        Image with get an aspect ratio and will be present in context
        """
        image = Image.objects.create(name='test.jpg')
        image._width = 50
        image._height = 200
        image.save()
        context = {}
        height, width, context = get_aspect_ratio_and_download_url(context=context, detail=True, file=image, height=40, width=40)
        self.assertIn('sidebar_image_ratio', context.keys())
        self.assertIn('download_url', context.keys())

    def test_file_icon_with_size(self):
        """
        File with not get an aspect ratio and will not be present in context
        """
        file = File.objects.create(name='test.pdf')
        context = {}
        height, width, context = get_aspect_ratio_and_download_url(context=context, detail=True, file=file, height=40, width=40)
        self.assertNotIn('sidebar_image_ratio', context.keys())
        self.assertIn('download_url', context.keys())

    def test_sidebar_image_ratio_format(self):
        """
        Test that sidebar_image_ratio is formatted as a string with 6 decimal places
        to ensure consistent formatting regardless of locale settings
        """
        image = Image.objects.create(name='test.jpg')
        image._width = 100
        image._height = 200
        image.save()
        context = {}
        height, width, context = get_aspect_ratio_and_download_url(context=context, detail=True, file=image, height=40, width=40)
        self.assertIsInstance(context['sidebar_image_ratio'], str)
        expected_ratio = '%.6f' % (image.width / 210)
        self.assertEqual(context['sidebar_image_ratio'], expected_ratio)
        self.assertEqual(context['sidebar_image_ratio'], '0.476190')


class AdditionalAdminFormsTests(TestCase):
    def setUp(self):
        self.superuser = create_superuser()
        self.client.login(username='admin', password='secret')
        self.img = create_image()
        self.image_name = 'test_file.jpg'
        self.filename = os.path.join(settings.FILE_UPLOAD_TEMP_DIR, self.image_name)
        self.img.save(self.filename, 'JPEG')
        with open(self.filename, 'rb') as upload:
            self.file_object = Image.objects.create(file=django.core.files.File(upload, name=self.image_name))
        self.payload = {
            'select_across': ['0'], 'index': ['0'],
            '_selected_action': [f'file-{self.file_object.pk}',]
        }
        self.url = reverse("admin:filer-directory_listing-unfiled_images")

    def tearDown(self):
        self.client.logout()
        os.remove(self.filename)

    def test_copy_form(self):
        response = self.client.post(self.url, {"action": ["copy_files_and_folders"], **self.payload})
        self.assertContains(response, '<p>There are no destination folders available.</p>')

        folder = Folder.objects.create(name="My Image Folder")
        response = self.client.post(self.url, {"action": ["copy_files_and_folders"], **self.payload})
        self.assertContains(response, ' <option value="1">/My Image Folder</option>')

        folder.delete()

    def test_move_form(self):
        response = self.client.post(self.url, {"action": ["move_files_and_folders"], **self.payload})
        self.assertContains(response, '<p>There are no destination folders available.</p>')

        folder = Folder.objects.create(name="My Image Folder")
        response = self.client.post(self.url, {"action": ["copy_files_and_folders"], **self.payload})
        self.assertContains(response, ' <option value="1">/My Image Folder</option>')

        folder.delete()

    def test_resize_form(self):
        response = self.client.post(self.url, {"action": ["resize_images"], **self.payload})
        self.assertContains(response, 'Warning: Images will be resized in-place and originals will be lost.')
        if DJANGO_VERSION < (6, 1):
            self.assertContains(response, '<div class="form-row field-crop field-upscale">')
        else:
            self.assertContains(
                response,
                '<div class="form-row flex-container form-multiline field-crop field-upscale">',
            )


class BreadcrumbsTests(TestCase):
    """Filer's admin templates must emit the breadcrumb markup the running Django styles.

    Django 6.1 replaced ``<div class="breadcrumbs">`` with ``<ol class="breadcrumbs">``
    and its CSS selectors are element-qualified, so a ``<div>`` renders unstyled (#1615).
    """

    def setUp(self):
        self.superuser = create_superuser()
        self.client.login(username='admin', password='secret')
        self.folder = Folder.objects.create(name="Breadcrumb Folder")

    def tearDown(self):
        self.client.logout()

    def assertBreadcrumbs(self, response):
        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")
        if DJANGO_VERSION < (6, 1):
            self.assertIn('<div class="breadcrumbs">', content)
            self.assertNotIn('<ol class="breadcrumbs">', content)
        else:
            self.assertIn('<ol class="breadcrumbs">', content)
            self.assertNotIn('<div class="breadcrumbs">', content)
            # Django 6.1 generates the separators from ``li::after``; emitting
            # them as well would show doubled chevrons.
            breadcrumbs = content.split('<ol class="breadcrumbs">')[1].split('</ol>')[0]
            self.assertNotIn('&rsaquo;', breadcrumbs)
            self.assertIn('aria-current="page"', breadcrumbs)

    def test_directory_listing_breadcrumbs(self):
        response = self.client.get(reverse("admin:filer-directory_listing", args=[self.folder.pk]))
        self.assertBreadcrumbs(response)

    def test_folder_change_form_breadcrumbs(self):
        response = self.client.get(reverse("admin:filer_folder_change", args=[self.folder.pk]))
        self.assertBreadcrumbs(response)

    def test_file_change_form_breadcrumbs(self):
        file_object = File.objects.create(
            original_filename="breadcrumb.txt",
            file=django.core.files.base.ContentFile(b"content", name="breadcrumb.txt"),
            folder=self.folder,
        )
        response = self.client.get(reverse("admin:filer_file_change", args=[file_object.pk]))
        self.assertBreadcrumbs(response)

    def test_delete_confirmation_breadcrumbs(self):
        response = self.client.get(reverse("admin:filer_folder_delete", args=[self.folder.pk]))
        self.assertBreadcrumbs(response)

    def test_django_version_gte(self):
        self.assertTrue(django_version_gte(*DJANGO_VERSION[:2]))
        self.assertTrue(django_version_gte(DJANGO_VERSION[0] - 1))
        self.assertFalse(django_version_gte(DJANGO_VERSION[0] + 1))
