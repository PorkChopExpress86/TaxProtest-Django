"""Brazoria County pages, mounted under /brazoria/ with ``brazoria_`` URL names."""

from counties.brazoria.adapter import adapter
from counties.common.urls import county_urlpatterns

urlpatterns = county_urlpatterns(adapter)
