import os
import re
import uuid
from urllib.parse import urlencode

from core.files import overwrite_file
from core.model_utils import DateTimePickerInput, DateTimePickerModelField
from core.models import File, Galley, SupplementaryFile, XSLFile
from django import forms
from django.conf import settings
from django.contrib import admin
from django.contrib.admin.widgets import RelatedFieldWidgetWrapper
from django.core.exceptions import PermissionDenied
from django.core.files import File as DjangoFile
from django.db.models import Q
from django.http import FileResponse, Http404, HttpRequest
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from submission.models import Article
from typesetting.models import GalleyProofing

from .admin_site import AdvancedAdminSite

advanced_admin_site = AdvancedAdminSite(name="advanced_admin")

# Bare article pk ("4050") or the "<journal code>_<pk>" label shown in wjs-review ("JQuant_4050").
ARTICLE_PK_RE = re.compile(r"(?:\w+?_)?(\d+)")


class ParamsWrapper(RelatedFieldWidgetWrapper):
    def __init__(self, wrapper, extra):
        """
        Add wrapper to wrap some extra context to url params.
        """
        super().__init__(
            wrapper.widget,
            wrapper.rel,
            wrapper.admin_site,
            wrapper.can_add_related,
            wrapper.can_change_related,
            wrapper.can_delete_related,
            wrapper.can_view_related,
        )
        self.extra = extra

    def get_context(self, name, value, attrs):
        """
        Add extra context to url params.
        """
        ctx = super().get_context(name, value, attrs)
        ctx["url_params"] += "&" + urlencode(self.extra)
        return ctx


class FileProxy(File):
    class Meta:
        proxy = True
        verbose_name = _("Manuscript file, ESM and admin file")
        verbose_name_plural = _("Manuscript files, ESM and admin files")


class SupplementaryFileProxy(SupplementaryFile):
    class Meta:
        proxy = True
        verbose_name = _("ESM")
        verbose_name_plural = _("ESM")

    def __str__(self):
        """Return the file label, falling back to the original filename as label is nullable."""
        return self.file.label or self.file.original_filename


class GalleyProofingProxy(GalleyProofing):
    class Meta:
        proxy = True
        verbose_name = _("Author's proofreading")
        verbose_name_plural = _("Author's proofreadings")


class FileSaveMixin:
    @staticmethod
    def file_save(instance, file_upload, journal) -> None:
        """
        Save file for the current instance, handling correct file path.
        """
        if instance.self_article_path():
            folder_structure = os.path.dirname(instance.self_article_path())  # noqa: PTH120
        else:
            folder_structure = os.path.dirname(instance.journal_path(journal=journal))  # noqa: PTH120
        path_parts = folder_structure.split("/")[-2:]
        overwrite_file(file_upload, instance, path_parts)


class ArticleSearchMixin:
    """
    Extend admin search to match files by their article's pk, identifiers and title.

    ``File.article_id`` is a plain integer (not a foreign key), so ``search_fields`` cannot traverse to
    ``Article``: matching article ids are looked up separately and used as a subquery. Most ESM are linked
    to their article only through ``file.article_id`` (not ``Article.supplementary_files``), so the
    ``SupplementaryFile`` admins use the same mechanism with ``article_id_lookup = "file__article_id"``.
    """

    article_id_lookup = "article_id"
    article_pk_re = ARTICLE_PK_RE

    def get_search_results(self, request, queryset, search_term):
        """
        Add files whose article pk, identifier (e.g. ``JCOM_4515``) or title matches the search term.

        The term is matched as a whole string, so multi-word title fragments work; the pk match is exact.
        """
        queryset_result, may_have_duplicates = super().get_search_results(request, queryset, search_term)
        term = search_term.strip()
        if term:
            article_filter = Q(identifier__identifier__icontains=term) | Q(title__icontains=term)
            if match := self.article_pk_re.fullmatch(term):
                article_filter |= Q(pk=int(match.group(1)))
            article_ids = Article.objects.filter(article_filter).values("pk")
            queryset_result |= queryset.filter(**{f"{self.article_id_lookup}__in": article_ids})
        return queryset_result, may_have_duplicates


FILE_FORM_LABELS = {"original_filename": _("Filename")}
FILE_FORM_HELP_TEXTS = {
    "label": _(
        "Shown on the site only for some file types: for report files, the report page says which name the site "
        "shows.",
    ),
    "description": _("Not shown on the site."),
}


class BaseFileForm(FileSaveMixin, forms.ModelForm):
    """Edit a file: label, filename and description, replacing the stored file when a new one is uploaded."""

    file_upload = forms.FileField(label=_("Upload file"), required=False)

    def __init__(self, *args, **kwargs):
        """Require the upload only when adding a file."""
        super().__init__(*args, **kwargs)
        self.fields["file_upload"].required = not self.instance.pk

    def clean_label(self):
        """Store a blank label as None, so the site falls back to the filename."""
        return self.cleaned_data.get("label") or None

    def save(self, commit=True):
        """
        Save the current instance, handling file uploads if provided.

        If a file is uploaded for an existing file, it processes and overwrites the file at the appropriate location
        based on the folder structure derived from the instance's paths: the filename then follows the uploaded file,
        unless a different one was typed in the same submit. New files are written by the admin instead, because
        they need the article from the request.

        :param commit: Flag to control whether changes are committed immediately
        :type commit: bool
        :return: The saved instance
        :rtype: object
        :raises AttributeError: If instance paths do not support `os.path.dirname`
        :raises OSError: If there is an issue accessing or modifying file paths
        """
        file_upload = self.cleaned_data.get("file_upload")
        if self.instance.pk and file_upload:
            # The form has already set the new values on the instance: replace the stored copy, so that the history
            # keeps the old filename, label and description.
            stored = type(self.instance).objects.get(pk=self.instance.pk)
            journal = stored.article.journal if stored.article else None
            self.file_save(instance=stored, file_upload=file_upload, journal=journal)
            self.instance.uuid_filename = stored.uuid_filename
            self.instance.mime_type = stored.mime_type
            if "original_filename" not in self.changed_data:
                self.instance.original_filename = stored.original_filename
        return super().save(commit=False)


class FileProxyForm(BaseFileForm):
    class Meta:
        model = FileProxy
        fields = ("label", "original_filename", "description", "owner", "mime_type", "privacy")
        labels = FILE_FORM_LABELS
        help_texts = FILE_FORM_HELP_TEXTS


# Types opened in the browser by the File pages' "Open" link: none of them can run scripts.
INLINE_MIME_TYPES = {"application/pdf", "image/gif", "image/jpeg", "image/png", "text/plain"}


def file_open_url(file: File) -> str:
    """Return the advanced admin URL that opens the current version of ``file`` in the browser."""
    return reverse("admin:core_file_open", args=[file.pk], current_app=advanced_admin_site.name)


class FileOpenMixin:
    """Add to a File admin a staff-only URL opening the current file, and a link to it on the change page."""

    readonly_fields = ("open_link",)

    def get_urls(self):
        """Prepend the URL opening the current file."""
        opts = self.opts
        return [
            path(
                "<path:object_id>/open/",
                self.admin_site.admin_view(self.open_file),
                name=f"{opts.app_label}_{opts.model_name}_open",
            ),
            *super().get_urls(),
        ]

    def open_file(self, request: HttpRequest, object_id: str) -> FileResponse:
        """
        Serve the current file, under its filename.

        Only types the browser cannot run are opened in the browser (``INLINE_MIME_TYPES``): the others are
        downloaded, so that an uploaded HTML or SVG file cannot run scripts with the admin's session.

        Raises:
            Http404: If the file does not exist, is missing on disk or is stored outside its article's folder.
            PermissionDenied: If the user can neither view nor change files.

        """
        file = self.get_object(request, object_id)
        if not file:
            raise Http404
        if not self.has_view_or_change_permission(request, file):
            raise PermissionDenied
        folder = os.path.realpath(os.path.join(settings.BASE_DIR, "files", "articles", str(file.article_id)))  # noqa: PTH118
        file_path = os.path.realpath(file.self_article_path())
        if not file_path.startswith(folder + os.sep) or not os.path.isfile(file_path):  # noqa: PTH113
            raise Http404
        mime_type = file.mime_type if file.mime_type and file.mime_type != "unknown" else "application/octet-stream"
        return FileResponse(
            open(file_path, "rb"),  # noqa: PTH123
            content_type=mime_type,
            as_attachment=mime_type not in INLINE_MIME_TYPES,
            filename=file.original_filename,
        )

    @admin.display(description=_("Current file"))
    def open_link(self, obj: File) -> str:  # noqa: PLR6301
        """Link to the current file, opening in a new tab."""
        if not obj or not obj.pk:
            return "-"
        return format_html('<a href="{}" target="_blank" rel="noopener">{}</a>', file_open_url(obj), _("Open"))


@admin.register(FileProxy, site=advanced_admin_site)
class FileAdmin(FileOpenMixin, ArticleSearchMixin, admin.ModelAdmin):
    list_display = ("original_filename", "label", "description")
    search_fields = ("original_filename", "label", "description")
    form = FileProxyForm
    # The stored name is a path under the article folder: editing it would let an upload write elsewhere.
    readonly_fields = (*FileOpenMixin.readonly_fields, "uuid_filename")

    def get_queryset(self, request):
        """
        Filter queryset excluding files without article_id.
        """
        qs = super().get_queryset(request)
        return qs.exclude(article_id=None)

    def has_add_permission(self, request: HttpRequest) -> bool:  # noqa: PLR6301
        """
        Determine if the user has permission to add an object.

        Current implementation blocks all users from adding new files.

        :param request: The HTTP request object containing user information and metadata
        :type request: HttpRequest
        :return: False indicating that the user does not have permission to add
        :rtype: bool
        """
        return False


@admin.register(SupplementaryFileProxy, site=advanced_admin_site)
class SupplementaryFileI(ArticleSearchMixin, admin.ModelAdmin):
    article_id_lookup = "file__article_id"
    list_display = ("file", "doi")
    search_fields = ("file__original_filename", "doi")
    autocomplete_fields = ("file",)


@admin.register(XSLFile, site=advanced_admin_site)
class XSLFileAdmin(admin.ModelAdmin):
    list_display = ("label",)
    search_fields = ("file__original_filename",)


class GalleyInline(admin.StackedInline):
    model = Galley
    autocomplete_fields = ("file", "css_file", "images", "xsl_file")
    extra = 0
    fields = ("label", "type", "sequence", "file", "css_file", "images", "xsl_file", "public")


class ArticleSearchFilterMixin:
    """
    Share search fields and filters across the advanced admin pages built on an article.

    Lookups are relative to the article: ``article_lookup_prefix`` is ``""`` on ``Article`` and ``"article__"`` on
    models linked to it (``ArticleSubmission``, ``ArticleWorkflow``). Title and names are matched ignoring
    diacritics (PostgreSQL ``unaccent`` on both the column and the term); the article pk, bare or as
    "<journal code>_<pk>", is matched exactly on top of the regular search.
    """

    article_lookup_prefix = ""
    # Defaults to the article's workflow state; set it on the ArticleWorkflow admin, where the state is local.
    workflow_state_lookup = None
    article_search_fields = (
        "identifier__identifier",
        "title__unaccent",
        "correspondence_author__email",
        "correspondence_author__first_name__unaccent",
        "correspondence_author__last_name__unaccent",
        "owner__email",
        "owner__first_name__unaccent",
        "owner__last_name__unaccent",
    )

    def __init__(self, *args, **kwargs):
        """
        Set ``search_fields`` from the article search fields, prefixed for the admin's model.

        An attribute rather than a ``get_search_fields()`` override: the admin checks read ``search_fields`` directly
        to validate the article autocompletes of other admins (admin.E040).
        """
        super().__init__(*args, **kwargs)
        self.search_fields = tuple(f"{self.article_lookup_prefix}{field}" for field in self.article_search_fields)

    def get_list_filter(self, request: HttpRequest) -> list[str]:
        """
        Return the article filters, prefixed for the admin's model.

        Built at runtime rather than in ``list_filter``: the workflow state lookup needs wjs_review, which wjs-themes
        and wjs-submission CI do not install.
        """
        prefix = self.article_lookup_prefix
        workflow_state_lookup = self.workflow_state_lookup or f"{prefix}articleworkflow__state"
        return [
            f"{prefix}journal",
            f"{prefix}stage",
            workflow_state_lookup,
            *(
                f"{prefix}{field}"
                for field in (
                    "is_import",
                    "peer_reviewed",
                    "date_submitted",
                    "date_accepted",
                    "date_declined",
                    "date_published",
                )
            ),
        ]

    def get_search_results(self, request, queryset, search_term):
        """Search the term in the search fields, and add the article matching it as a pk or label."""
        queryset_result, may_have_duplicates = super().get_search_results(request, queryset, search_term)
        term = search_term.strip()
        if match := ARTICLE_PK_RE.fullmatch(term):
            queryset_result |= queryset.filter(**{f"{self.article_lookup_prefix}pk": int(match.group(1))})
        return queryset_result, may_have_duplicates


@admin.register(Article, site=advanced_admin_site)
class ArticleAdmin(ArticleSearchFilterMixin, FileSaveMixin, admin.ModelAdmin):
    LABELS = {
        "data_figure_files": "Administrative files",
        "comments_editor": "Author's cover letter (v1)",
    }
    FILE_FIELDS = ("source_files", "manuscript_files", "data_figure_files", "supplementary_files")

    readonly_fields = ("title",)
    fields = (
        "title",
        "source_files",
        "manuscript_files",
        "data_figure_files",
        "supplementary_files",
        "date_published",
        "comments_editor",
    )

    autocomplete_fields = FILE_FIELDS
    list_display = ["title", "pubid", "journal", "state", "identifier_display"]
    ordering = ("-pk",)
    inlines = (GalleyInline,)

    formfield_overrides = {
        DateTimePickerModelField: {"widget": DateTimePickerInput},
    }

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        """
        Set correct labels.
        """
        if db_field.name in self.LABELS:
            kwargs["label"] = self.LABELS[db_field.name]
        ff = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name in self.FILE_FIELDS:
            object_id = request.resolver_match.kwargs.get("object_id")
            if object_id:
                ff.widget = ParamsWrapper(ff.widget, {"article": object_id})
        return ff

    @admin.display(description="identifier")
    def identifier_display(self, obj: Article) -> str:  # noqa: PLR6301
        """
        Return the article's identifier for the admin list display.

        Not named "identifier" directly: identifiers.Identifier.article has no related_name,
        so its reverse query name is also "identifier", which Django 5.x's admin.E109 check
        now flags when a list_display item resolves to a reverse FK relation instead of a
        plain attribute. Renaming this display method sidesteps the field lookup entirely.
        """
        return obj.identifier

    def has_add_permission(self, request: HttpRequest) -> bool:  # noqa: PLR6301
        """
        Determine if the user has permission to add an object.

        Current implementation blocks all users from adding new articles.

        :param request: The HTTP request object containing user information and metadata
        :type request: HttpRequest
        :return: False indicating that the user does not have permission to add
        :rtype: bool
        """
        return False

    def state(self, obj: Article) -> str:  # noqa: PLR6301
        """
        Retrieve the display name of the current state of the object's workflow.

        :param obj: The object whose workflow state display name is retrieved
        :type obj: Article
        :return: The display name of the current state of the object's workflow
        :rtype: str
        """
        return obj.articleworkflow.get_state_display() if hasattr(obj, "articleworkflow") else None

    def pubid(self, obj: Article) -> str:  # noqa: PLR6301
        """
        Retrieve the pubid of the article.

        :param obj: The object whose workflow state display name is retrieved
        :type obj: Article
        :return: The pubid of the article
        :rtype: str
        """
        return obj.get_pubid()

    def save_related(self, request, form, formsets, change):
        """
        Recalculate the file path of the article file.
        """
        super().save_related(request, form, formsets, change)
        changed = [f for f in self.FILE_FIELDS if f in form.changed_data]
        for field in changed:
            self.recalc_file_path(article=form.instance, field_name=field)

    def recalc_file_path(self, article, field_name) -> None:
        """
        Recalculate the file path of the article file with the given field name.
        """
        files = getattr(article, field_name).all()
        for article_file in files:
            if field_name == "supplementary_files":
                article_file = article_file.file  # noqa: PLW2901

            if article_file.article_id and article_file.article_id != article.pk:
                old_article = Article.objects.get(pk=article_file.article_id)
                file_upload_path = article_file.get_file_path(old_article)
                if os.path.isfile(file_upload_path):  # noqa: PTH113
                    with open(file_upload_path, "rb") as f:  # noqa: PTH123
                        file_upload = DjangoFile(f, name=os.path.basename(file_upload_path))  # noqa: PTH119

                        article_file.article_id = article.pk
                        article_file.uuid_filename = str(uuid.uuid4())
                        article_file.save()
                        self.file_save(instance=article_file, file_upload=file_upload, journal=article.journal)
                    os.unlink(file_upload_path)  # noqa: PTH108


@admin.register(GalleyProofingProxy, site=advanced_admin_site)
class GalleyProofingAdmin(admin.ModelAdmin):
    """
    Admin interface for managing GalleyProofing notes.
    """

    fields = ("notes",)
    list_display = ("article_pubid", "article_title", "article_journal", "manager", "proofreader", "round")

    list_filter = ("round__article__journal",)
    search_fields = (
        "round__article__identifier__identifier",
        "manager__email",
        "proofreader__email",
    )

    def article_pubid(self, obj: GalleyProofing) -> str:  # noqa: PLR6301
        """
        Retrieve the Article.pubid.

        :param obj: The object whose workflow state display name is retrieved
        :type obj: GalleyProofing
        :return: The pubid of the round article
        :rtype: str
        """
        return obj.round.article.get_pubid()

    def article_title(self, obj: GalleyProofing) -> str:  # noqa: PLR6301
        """
        Retrieve the Article.title.

        :param obj: The object whose workflow state display name is retrieved
        :type obj: GalleyProofing
        :return: The title of the round article
        :rtype: str
        """
        return obj.round.article.title

    def article_journal(self, obj: GalleyProofing) -> str:  # noqa: PLR6301
        """
        Retrieve the Article.journal.

        :param obj: The object whose workflow state display name is retrieved
        :type obj: GalleyProofing
        :return: The journal of the round article
        :rtype: str
        """
        return obj.round.article.journal.name if obj.round.article.journal else None


@admin.register(SupplementaryFile, site=advanced_admin_site)
class SupplementaryFileAutocompleteAdmin(ArticleSearchMixin, admin.ModelAdmin):
    article_id_lookup = "file__article_id"
    search_fields = ("doi", "file__original_filename", "file__description", "file__label")

    def has_module_permission(self, request):  # noqa: PLR6301
        """
        Do not show it by default.
        """
        return False


class FileForm(BaseFileForm):
    class Meta:
        model = File
        fields = ("label", "original_filename", "description", "owner", "privacy")
        labels = FILE_FORM_LABELS
        help_texts = FILE_FORM_HELP_TEXTS


@admin.register(File, site=advanced_admin_site)
class FileAutocompleteAdmin(FileOpenMixin, ArticleSearchMixin, FileSaveMixin, admin.ModelAdmin):
    search_fields = ("original_filename", "label", "description")

    form = FileForm

    def get_queryset(self, request):
        """
        Filter queryset excluding files without article_id.
        """
        qs = super().get_queryset(request)
        return qs.exclude(article_id=None)

    def has_module_permission(self, request):  # noqa: PLR6301
        """
        Do not show it by default.
        """
        return False

    def save_model(self, request, obj, form, change):
        """
        Write file in the right path.
        """
        super().save_model(request, obj, form, change)
        if not change and not obj.article_id:
            obj.article_id = int(request.GET["article"])

            file_upload = form.cleaned_data.get("file_upload")

            if file_upload:
                obj.uuid_filename = str(uuid.uuid4())
                obj.save()
                self.file_save(instance=obj, file_upload=file_upload, journal=request.journal)

    class Meta:
        model = File
