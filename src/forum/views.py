import logging

from django.contrib import messages
from django.contrib.auth import authenticate, login
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

@login_required
def forum_list_view(request):
    """
    List of forums.
    """
    return render(
        request, "forum/forums.html", {}
    )

@login_required
def forum_detail_view(request):
    """
    Public user profile page.
    """
