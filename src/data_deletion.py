"""Complete, cascading deletion of user data.

Two entry points, both of which must actually ERASE rows rather than flip a
flag — a "disconnected" row still contains the person's data:

- ``delete_user_data`` — full erasure for a user of this app (the GDPR/CCPA
  right to erasure, and what the privacy policy promises). Runs when a signed-in
  user asks to delete their account.

- ``delete_ebay_connection_data`` — erasure for a matched eBay connection, run
  when eBay sends a Marketplace Account Deletion notification. eBay's data is
  spread over a ``MarketplaceAccount`` (tokens), ``Listing`` rows synced from
  eBay, and the user's eBay API keys, so all three are removed.

Deletion semantics for teams (listings are team-scoped, not user-scoped):

- A team the user shares with others is KEPT, because its listings belong to the
  whole team; only the user's membership is removed.
- A team the user is the sole member of is DELETED together with its listings,
  because those listings are exclusively theirs.
"""

from typing import Dict

from src.config import config
from src.models import (
    AuthSession,
    Listing,
    MarketplaceAccount,
    PendingSignup,
    Team,
    TeamJoinRequest,
    TeamMembership,
    User,
    UserMarketplaceCredential,
)


def delete_user_data(db, user_id: int) -> Dict[str, object]:
    """Erase a user and everything attributable to them.

    Returns a summary dict with ``"deleted": True`` and counts, or
    ``{"deleted": False, "error": ...}`` when it must refuse.
    """
    user = db.get(User, user_id)
    if not user:
        return {"deleted": False, "error": "Account not found"}

    # The bootstrap local admin is the migration's anchor (it adopts orphaned
    # listings and owns the Default Team). Deleting it would strand the
    # instance, so refuse it explicitly.
    if user.provider == "local":
        return {
            "deleted": False,
            "error": "The local administrator account cannot be deleted.",
        }

    memberships = (
        db.query(TeamMembership).filter(TeamMembership.user_id == user_id).all()
    )
    team_ids = [m.team_id for m in memberships]

    # Split teams into "solely mine" (delete whole team + listings) and "shared"
    # (keep the team and its listings, remove only my membership).
    sole_team_ids = []
    for team_id in team_ids:
        others = (
            db.query(TeamMembership)
            .filter(TeamMembership.team_id == team_id,
                    TeamMembership.user_id != user_id)
            .count()
        )
        if others == 0:
            sole_team_ids.append(team_id)

    from src.models import ListingGroup

    listings_deleted = 0
    join_requests_deleted = 0

    # Shared teams: if the departing user was the last owner, promote the oldest
    # remaining member to owner and replace/clear Team.created_by_email so no
    # PII of the deleted user survives GDPR erasure.
    shared_team_ids = [tid for tid in team_ids if tid not in sole_team_ids]
    for tid in shared_team_ids:
        remaining_owners = (
            db.query(TeamMembership)
            .filter(
                TeamMembership.team_id == tid,
                TeamMembership.user_id != user_id,
                TeamMembership.role == "owner",
            )
            .count()
        )
        promoted_email = None
        if remaining_owners == 0:
            successor = (
                db.query(TeamMembership)
                .filter(
                    TeamMembership.team_id == tid,
                    TeamMembership.user_id != user_id,
                )
                .order_by(TeamMembership.id)
                .first()
            )
            if successor:
                successor.role = "owner"
                succ_user = db.get(User, successor.user_id)
                if succ_user and succ_user.email:
                    promoted_email = succ_user.email
        team_row = db.get(Team, tid)
        if team_row and user.email and team_row.created_by_email == user.email:
            team_row.created_by_email = promoted_email

    if sole_team_ids:
        # Collect orphaned group IDs and uploaded image URLs before deleting rows.
        sole_listings = (
            db.query(Listing.group_id, Listing.image_url, Listing.images_json)
            .filter(Listing.team_id.in_(sole_team_ids))
            .all()
        )
        orphan_group_ids = {row[0] for row in sole_listings if row[0] is not None}
        image_urls = set()
        for _gid, img_url, imgs in sole_listings:
            if img_url:
                image_urls.add(img_url)
            if isinstance(imgs, list):
                for u in imgs:
                    if isinstance(u, str) and u:
                        image_urls.add(u)

        listings_deleted = (
            db.query(Listing)
            .filter(Listing.team_id.in_(sole_team_ids))
            .delete(synchronize_session=False)
        )
        if orphan_group_ids:
            db.query(ListingGroup).filter(ListingGroup.id.in_(orphan_group_ids)).delete(
                synchronize_session=False
            )
        join_requests_deleted += (
            db.query(TeamJoinRequest)
            .filter(TeamJoinRequest.team_id.in_(sole_team_ids))
            .delete(synchronize_session=False)
        )
        db.query(Team).filter(Team.id.in_(sole_team_ids)).delete(
            synchronize_session=False)

        # Best-effort cleanup of local/S3 uploaded images for erased listings.
        try:
            from src import storage
            if hasattr(storage, "delete_image"):
                for u in image_urls:
                    storage.delete_image(u)
        except Exception:
            pass

    memberships_deleted = (
        db.query(TeamMembership)
        .filter(TeamMembership.user_id == user_id)
        .delete(synchronize_session=False)
    )

    # Join requests the user made to others, and requests others made to them.
    join_requests_deleted += (
        db.query(TeamJoinRequest)
        .filter(TeamJoinRequest.requester_user_id == user_id)
        .delete(synchronize_session=False)
    )
    if user.email:
        join_requests_deleted += (
            db.query(TeamJoinRequest)
            .filter(TeamJoinRequest.owner_email == user.email)
            .delete(synchronize_session=False)
        )

    accounts_deleted = (
        db.query(MarketplaceAccount)
        .filter(MarketplaceAccount.user_id == user_id)
        .delete(synchronize_session=False)
    )
    credentials_deleted = (
        db.query(UserMarketplaceCredential)
        .filter(UserMarketplaceCredential.user_id == user_id)
        .delete(synchronize_session=False)
    )
    sessions_deleted = (
        db.query(AuthSession)
        .filter(AuthSession.user_id == user_id)
        .delete(synchronize_session=False)
    )

    # A confirmed account should not have a pending signup, but erase the address
    # anyway so "delete my data" is complete regardless of where the email lives.
    if user.email:
        db.query(PendingSignup).filter(PendingSignup.email == user.email).delete(
            synchronize_session=False)

    db.delete(user)
    db.commit()

    return {
        "deleted": True,
        "listings": listings_deleted,
        "teams": len(sole_team_ids),
        "memberships": memberships_deleted,
        "marketplace_accounts": accounts_deleted,
        "credentials": credentials_deleted,
        "sessions": sessions_deleted,
        "join_requests": join_requests_deleted,
    }


def delete_marketplace_data(db, user_id: int, platform: str) -> Dict[str, object]:
    """Disconnect one marketplace and erase just that marketplace's data.

    Removes the ``MarketplaceAccount`` (OAuth tokens), the user's API keys for
    that platform, and the listings synced from that platform in teams the user
    is the sole member of. Shared teams are left untouched because their listings
    cannot be attributed to one user's connection.

    Other marketplaces and the user's account are not affected.
    """
    account_deleted = (
        db.query(MarketplaceAccount)
        .filter(MarketplaceAccount.user_id == user_id,
                MarketplaceAccount.platform == platform)
        .delete(synchronize_session=False)
    )
    credentials_deleted = (
        db.query(UserMarketplaceCredential)
        .filter(UserMarketplaceCredential.user_id == user_id,
                UserMarketplaceCredential.platform == platform)
        .delete(synchronize_session=False)
    )

    memberships = (
        db.query(TeamMembership).filter(TeamMembership.user_id == user_id).all()
        if user_id else []
    )
    sole_team_ids = []
    for m in memberships:
        others = (
            db.query(TeamMembership)
            .filter(TeamMembership.team_id == m.team_id,
                    TeamMembership.user_id != user_id)
            .count()
        )
        if others == 0:
            sole_team_ids.append(m.team_id)

    listings_deleted = 0
    if sole_team_ids:
        listings_deleted = (
            db.query(Listing)
            .filter(Listing.team_id.in_(sole_team_ids),
                    Listing.platform == platform)
            .delete(synchronize_session=False)
        )

    db.commit()
    return {
        "marketplace_account": account_deleted,
        "credentials": credentials_deleted,
        "listings": listings_deleted,
    }


def delete_ebay_connection_data(db, account: MarketplaceAccount) -> Dict[str, object]:
    """Erase one matched eBay connection and its data.

    Removes the ``MarketplaceAccount`` (tokens), the owning user's eBay API
    keys, and the eBay listings held in teams that user is the sole member of.
    Shared teams are left untouched because their eBay listings cannot be
    attributed to one connection.

    Returns counts. The caller still records the notification for audit.
    """
    user_id = account.user_id

    # eBay listings in teams this user is the sole member of. Anything else is
    # shared and stays.
    memberships = (
        db.query(TeamMembership).filter(TeamMembership.user_id == user_id).all()
        if user_id else []
    )
    sole_team_ids = []
    for m in memberships:
        others = (
            db.query(TeamMembership)
            .filter(TeamMembership.team_id == m.team_id,
                    TeamMembership.user_id != user_id)
            .count()
        )
        if others == 0:
            sole_team_ids.append(m.team_id)

    listings_deleted = 0
    if sole_team_ids:
        listings_deleted = (
            db.query(Listing)
            .filter(Listing.team_id.in_(sole_team_ids),
                    Listing.platform == "ebay")
            .delete(synchronize_session=False)
        )

    credentials_deleted = 0
    if user_id:
        credentials_deleted = (
            db.query(UserMarketplaceCredential)
            .filter(UserMarketplaceCredential.user_id == user_id,
                    UserMarketplaceCredential.platform == "ebay")
            .delete(synchronize_session=False)
        )

    db.delete(account)
    db.commit()

    return {
        "marketplace_account": 1,
        "listings": listings_deleted,
        "credentials": credentials_deleted,
    }
