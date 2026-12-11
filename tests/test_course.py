"""The course's copies of the labs: the tile drawings (public/js/core/lab-art.js) and every lab's page, which the lab
breaks show in full (public/js/core/lab-catalog.js), must match the labs' own (klab/ui/art.js, klab/catalog.py and
klab/labs.py). After changing a lab, run python3 -m klab.coursecopy from labs/ to write the course's copy again.

The labs live in labs/ in the course repo (since Dec 3, 2026); these tests skip in a copy without the course,
such as the public kentik-training-labs repo students clone."""
import os
import unittest

from klab import catalog, coursecopy

HERE = os.path.dirname(os.path.abspath(__file__))
LABS = os.path.dirname(HERE)
COURSE = os.path.dirname(LABS)
ART = os.path.join(COURSE, "public", "js", "core", "lab-art.js")
CATALOG = os.path.join(COURSE, "public", "js", "core", "lab-catalog.js")
BREAKS = os.path.join(COURSE, "public", "js", "lessons", "lab-breaks.js")


def read(path):
    with open(path) as f:
        return f.read()


@unittest.skipUnless(os.path.exists(ART) and os.path.exists(CATALOG), "not inside the course repo")
class CourseCopiesTest(unittest.TestCase):
    def test_the_tile_drawings_match(self):
        ours = read(os.path.join(LABS, "klab", "ui", "art.js"))
        theirs = read(ART)
        self.assertEqual(ours[ours.index("window.KlabArt = (() => {") + len("window.KlabArt"):],
                         theirs[theirs.index("K.LabArt = (() => {") + len("K.LabArt"):])

    def test_the_course_has_every_lab_page_as_it_is(self):
        self.assertEqual(read(CATALOG), coursecopy.course_js(),
                         "public/js/core/lab-catalog.js is out of date: run python3 -m klab.coursecopy from labs/")

    def test_every_break_shows_a_lab_the_catalog_has(self):
        text = read(BREAKS)
        ids = set(lab["id"] for lab in catalog.LABS)
        block = text[text.index("const BREAKS = ["):text.index("];", text.index("const BREAKS = ["))]
        import re
        for tiles in re.findall(r"tiles: \[([^\]]*)\]", block):
            for tid in re.findall(r"'([^']+)'", tiles):
                self.assertIn(tid, ids, "lab-breaks.js names a lab the catalog lacks: %s" % tid)


if __name__ == "__main__":
    unittest.main()
