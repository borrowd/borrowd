from django import template
from django.utils.html import conditional_escape
from django.utils.safestring import SafeString, mark_safe

register = template.Library()


@register.filter
def escape_quotes(value: str) -> SafeString:
    """Make translated text with variables safe inside a double-quoted attribute.

    `{% blocktranslate %}` escapes the variables it inserts but not the
    translation around them, so a `"` in a translation would end the
    attribute. `force_escape` would escape the variables a second time; this
    replaces only the quotes that are left.
    """
    return mark_safe(conditional_escape(value).replace('"', "&quot;"))
