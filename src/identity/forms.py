from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from identity.models import UserPrivacySettings

User = get_user_model()

_PRIVACY_SELECT_CLASS = (
    "w-full bg-slate-800/50 rounded-lg px-4 py-3 text-slate-200 "
    "border border-slate-700 focus:border-nex-primary focus:outline-none transition"
)
_PRIVACY_CHECKBOX_CLASS = (
    "h-4 w-4 rounded border-slate-600 bg-slate-800 text-nex-primary "
    "focus:ring-nex-primary"
)


class SignUpForm(forms.Form):
    email = forms.EmailField(
        required=True,
        widget=forms.EmailInput(
            attrs={
                "class": "w-full px-4 py-3 rounded-lg bg-gray-50 border border-gray-300 focus:border-blue-500 focus:bg-white focus:ring-2 focus:ring-blue-200 transition duration-200 outline-none",
                "placeholder": "you@example.com",
                "autocomplete": "email",
            }
        ),
    )

    invite_code = forms.CharField(widget=forms.HiddenInput(), required=False)

    class Meta:
        model = User
        fields = ("email", "invite_code")

    def clean_email(self):
        email = self.cleaned_data.get("email")
        if not email:
            raise forms.ValidationError("Email is required.")
        email = email.lower()
        if User.objects.filter(email=email).exists():
            raise forms.ValidationError("This email is already registered.")
        return email


class ProfileSetupForm(UserCreationForm):
    class Meta:
        model = User
        fields = ["username", "bio", "password1", "password2"]

        widgets = {
            "username": forms.TextInput(
                attrs={
                    "class": "w-full px-4 py-3 rounded-lg bg-gray-50 border border-gray-300 focus:border-blue-500 focus:bg-white focus:ring-2 focus:ring-blue-200 transition duration-200 outline-none",
                    "placeholder": "Choose a username...",
                }
            ),
            "password1": forms.PasswordInput(
                attrs={
                    "class": "w-full px-4 py-3 rounded-lg bg-gray-50 border border-gray-300 focus:border-blue-500 focus:bg-white focus:ring-2 focus:ring-blue-200 transition duration-200 outline-none",
                    "placeholder": "Create a password...",
                }
            ),
            "password2": forms.PasswordInput(
                attrs={
                    "class": "w-full px-4 py-3 rounded-lg bg-gray-50 border border-gray-300 focus:border-blue-500 focus:bg-white focus:ring-2 focus:ring-blue-200 transition duration-200 outline-none",
                    "placeholder": "Re-enter password...",
                }
            ),
            "bio": forms.Textarea(
                attrs={
                    "rows": 4,
                    "class": "w-full px-4 py-3 rounded-lg bg-gray-50 border border-gray-300 focus:border-blue-500 focus:bg-white transition outline-none resize-none",
                    "placeholder": "Tell the network who you are...",
                }
            ),
        }

    def save(self, commit=True):
        user = super().save(commit=False)
        password = self.cleaned_data.get("password1")
        if password:
            user.set_password(password)

        if commit:
            user.save()
        return user


class ProfileEditForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ["bio"]

        widgets = {
            "bio": forms.Textarea(
                attrs={
                    "rows": 4,
                    "class": "w-full bg-slate-800/50 rounded-lg px-4 py-3 text-slate-200 placeholder-slate-500 border border-slate-700 focus:border-nex-primary focus:outline-none transition resize-none",
                    "placeholder": "Tell the network who you are...",
                }
            )
        }

    def save(self, commit=True):
        user = super().save(commit=False)
        if commit:
            user.save()
        return user


class PrivacySettingsForm(forms.ModelForm):
    """Plain-language controls for who can see and interact with a user."""

    class Meta:
        model = UserPrivacySettings
        fields = [
            "profile_visibility",
            "profile_posts_visibility",
            "who_can_post_on_profile",
            "who_can_reply_to_my_threads",
            "who_can_mention_me",
            "show_activity",
        ]
        labels = {
            "profile_visibility": "Who can see your profile?",
            "profile_posts_visibility": "Who can see posts in your space?",
            "who_can_post_on_profile": "Who can post in your space?",
            "who_can_reply_to_my_threads": "Who can reply to your threads?",
            "who_can_mention_me": "Who can mention you?",
            "show_activity": "Show your activity",
        }
        help_texts = {
            "profile_visibility": (
                "Choose who can open your profile page. You can change this at "
                "any time."
            ),
            "profile_posts_visibility": (
                "Choose who can see posts in your profile space. This only "
                "affects your space, not public forums."
            ),
            "who_can_post_on_profile": (
                "Choose who can start a conversation in your profile space."
            ),
            "who_can_reply_to_my_threads": (
                "Choose who can reply to discussions you start."
            ),
            "who_can_mention_me": ("Choose who can mention you in posts and replies."),
            "show_activity": (
                "Let others see which forums you have been active in. Keep this "
                "off if you would rather not share that."
            ),
        }
        widgets = {
            "profile_visibility": forms.Select(attrs={"class": _PRIVACY_SELECT_CLASS}),
            "profile_posts_visibility": forms.Select(
                attrs={"class": _PRIVACY_SELECT_CLASS}
            ),
            "who_can_post_on_profile": forms.Select(
                attrs={"class": _PRIVACY_SELECT_CLASS}
            ),
            "who_can_reply_to_my_threads": forms.Select(
                attrs={"class": _PRIVACY_SELECT_CLASS}
            ),
            "who_can_mention_me": forms.Select(attrs={"class": _PRIVACY_SELECT_CLASS}),
            "show_activity": forms.CheckboxInput(
                attrs={"class": _PRIVACY_CHECKBOX_CLASS}
            ),
        }
