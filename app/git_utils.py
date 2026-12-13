"""Git utilities for persisting routes changes to the repository."""
from __future__ import annotations

import logging
import os
from pathlib import Path

try:
    import git
except ImportError:
    git = None

logger = logging.getLogger("metrooffice")

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def is_git_available() -> bool:
    """Check if git operations are available."""
    return git is not None and os.environ.get("GIT_TOKEN") is not None


def get_git_repo() -> git.Repo | None:
    """Get the git repository object, or None if not available."""
    if not is_git_available():
        return None
    try:
        repo = git.Repo(PROJECT_ROOT)
        return repo
    except git.exc.InvalidGitRepositoryError:
        logger.warning("Not a valid git repository at %s", PROJECT_ROOT)
        return None


def commit_routes_change(message: str) -> bool:
    """
    Commit changes to routes.yaml to git.
    
    Returns True if commit succeeded, False otherwise.
    """
    if not is_git_available():
        logger.info("Git persistence not available (GIT_TOKEN not set)")
        return False
    
    try:
        repo = get_git_repo()
        if repo is None:
            return False
        
        routes_file = PROJECT_ROOT / "config" / "routes.yaml"
        
        # Check if file has changes
        if routes_file not in [item.a_path for item in repo.index.diff(None)]:
            logger.info("No changes to routes.yaml, skipping commit")
            return True
        
        # Stage the file
        repo.index.add([str(routes_file)])
        
        # Commit
        repo.index.commit(message)
        logger.info(f"Committed routes change: {message}")
        return True
    except Exception as e:
        logger.error(f"Failed to commit routes change: {e}")
        return False


def pull_latest_routes() -> bool:
    """
    Pull latest routes from origin.
    
    Returns True if pull succeeded or no updates, False on error.
    """
    if not is_git_available():
        logger.info("Git persistence not available (GIT_TOKEN not set)")
        return True
    
    try:
        repo = get_git_repo()
        if repo is None:
            return True
        
        repo.remotes.origin.pull()
        logger.info("Pulled latest routes from origin")
        return True
    except Exception as e:
        logger.warning(f"Failed to pull latest routes: {e} (using local routes)")
        return False
