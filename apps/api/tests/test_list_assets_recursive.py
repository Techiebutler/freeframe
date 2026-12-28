"""`GET /projects/{id}/assets?recursive=true`: the assets of a folder and of every
folder below it, which is what the Flatten Folders view shows.

Before, Flatten Folders only hid the folder cards and kept listing the one level
on screen, so a project kept in folders looked empty with it on. A folder in the
trash ends its branch: what lies below it is in the trash with it.
"""


def _tree(seed):
    """A project with assets at the root and three levels down, a sibling
    folder, a trashed folder with a live child, and a second project."""
    owner = seed.user()
    project = seed.project(owner)
    shots = seed.folder(project, owner, name="shots")
    day1 = seed.folder(project, owner, name="day1", parent=shots)
    takes = seed.folder(project, owner, name="takes", parent=day1)
    other = seed.folder(project, owner, name="other")
    trashed = seed.folder(project, owner, name="trashed", parent=shots, deleted=True)
    under_trashed = seed.folder(project, owner, name="under", parent=trashed)

    for name, folder in [
        ("at-root", None), ("in-shots", shots), ("in-day1", day1), ("in-takes", takes),
        ("in-other", other), ("in-trashed", trashed), ("under-trashed", under_trashed),
    ]:
        seed.asset(project, owner, name=name, folder=folder)
    seed.asset(project, owner, name="deleted-in-day1", folder=day1, deleted=True)

    elsewhere = seed.project(owner, name="elsewhere")
    seed.asset(elsewhere, owner, name="other-project")
    return owner, project, shots, trashed


def _names(client, project, query):
    res = client.get(f"/projects/{project.id}/assets?{query}")
    assert res.status_code == 200, res.text
    return sorted(a["name"] for a in res.json())


def test_a_folder_lists_everything_below_it(seed, as_user):
    owner, project, shots, _ = _tree(seed)
    assert _names(as_user(owner), project, f"folder_id={shots.id}&recursive=true") == [
        "in-day1", "in-shots", "in-takes",
    ]


def test_the_root_lists_the_whole_project_outside_the_trash(seed, as_user):
    owner, project, _, _ = _tree(seed)
    expected = ["at-root", "in-day1", "in-other", "in-shots", "in-takes"]
    assert _names(as_user(owner), project, "folder_id=root&recursive=true") == expected
    assert _names(as_user(owner), project, "recursive=true") == expected


def test_a_trashed_folder_lists_nothing(seed, as_user):
    owner, project, _, trashed = _tree(seed)
    assert _names(as_user(owner), project, f"folder_id={trashed.id}&recursive=true") == []


def test_without_recursive_a_folder_lists_its_own_level(seed, as_user):
    owner, project, shots, _ = _tree(seed)
    assert _names(as_user(owner), project, f"folder_id={shots.id}") == ["in-shots"]
    assert _names(as_user(owner), project, "folder_id=root") == ["at-root"]
