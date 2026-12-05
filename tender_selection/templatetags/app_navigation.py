from django import template

from mysite.navigation import navigation_for

register = template.Library()


@register.simple_tag(takes_context=True)
def app_navigation(context):
    return navigation_for(context["request"], context)
