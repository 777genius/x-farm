"""Follow and unfollow on the new X layout's profile header."""
import re

from .errors import BrowserActionError


class ModernFollowMixin:
    def _relationship_button(self, handle, *verbs):
        """The header button names its account; suggestions for others never match."""
        return self.page.locator(", ".join(
            f'main button[aria-label="{verb} @{handle}" i]:not(article *, aside *, li *)' for verb in verbs))

    async def _modern_relationship(self, handle):
        """(identity, follow, following) on the new layout's profile, or None on the old one."""
        follow = self._relationship_button(handle, "Follow")
        # Under the pointer, "Following" is renamed to "Unfollow".
        following = self._relationship_button(handle, "Following", "Unfollow")
        legacy = self.page.get_by_test_id("UserName")
        await self._wait_visible(legacy.or_(follow).or_(following).locator("visible=true"))
        if await legacy.count():
            return None
        await self._wait_started()
        identity = self._profile_identity(handle)
        await self._wait_visible(identity)
        await self._verify_profile_target(identity, handle)
        return identity, follow, following

    @staticmethod
    async def _shows_only(control, other):
        return await control.count() == 1 and await control.is_visible() and not await other.count()

    async def _observe_relationship(self, identity, handle, shown, gone):
        async def observed():
            try:
                await self._verify_profile_target(identity, handle)
            except BrowserActionError:
                raise BrowserActionError("outcome_unknown") from None
            return await self._shows_only(shown, gone)
        await self._control_observe(observed)

    async def _follow_modern(self, handle, identity, follow, following):
        if await self._shows_only(following, follow):
            return self._result("follow", "already_done", handle=handle, observed="following_control")
        if not await self._shows_only(follow, following):
            raise BrowserActionError("unsupported_dom")
        await self._verify_profile_target(identity, handle)
        self._before_write()
        async with self._server_confirmation("follow", handle=handle) as by_button:
            await follow.click()
            if by_button:
                await self._observe_relationship(identity, handle, following, follow)
        return self._result("follow", handle=handle, observed="following_control" if by_button else "server_answer")

    async def _unfollow_modern(self, handle, identity, follow, following):
        from .modern_write import _MODERN_DIALOG
        if await self._shows_only(follow, following):
            return self._result("unfollow_profile", "already_done", handle=handle)
        if not await self._shows_only(following, follow):
            raise BrowserActionError("unsupported_dom")
        await self._verify_profile_target(identity, handle)
        self._before_write()
        await following.click()  # Only asks for confirmation.
        dialog = self.page.locator(_MODERN_DIALOG).filter(has=self.page.get_by_role(
            "heading", name=re.compile(rf"^Unfollow @{handle}\?$", re.I)))
        await self._wait_visible(dialog)
        confirm = dialog.get_by_role("button", name="Unfollow", exact=True)
        if await dialog.count() != 1 or await confirm.count() != 1:
            raise BrowserActionError("unsupported_dom")
        await self._verify_profile_target(identity, handle)
        self._before_write()
        async with self._server_confirmation("unfollow", handle=handle) as by_button:
            await confirm.click()
            if by_button:
                await self._observe_relationship(identity, handle, follow, following)
        return self._result("unfollow_profile", handle=handle, observed="follow_control" if by_button else "server_answer")
