"""The course's copies of the labs: the tile drawings (public/js/core/lab-art.js) and the tile text on the lab
breaks (public/js/lessons/lab-breaks.js) must match the labs' own (klab/ui/art.js and klab/catalog.py).

The labs live in labs/ in the course repo (since Dec 3, 2026); these tests skip in a copy without the course,
such as the public kentik-training-labs repo students clone."""
import os
import unittest

from klab import catalog

HERE = os.path.dirname(os.path.abspath(__file__))
LABS = os.path.dirname(HERE)
COURSE = os.path.dirname(LABS)
ART = os.path.join(COURSE, "public", "js", "core", "lab-art.js")
BREAKS = os.path.join(COURSE, "public", "js", "lessons", "lab-breaks.js")


def read(path):
    with open(path) as f:
        return f.read()


def js(text):
    """A string as lab-breaks.js writes it: in single quotes, with ' escaped."""
    return "'%s'" % text.replace("\\", "\\\\").replace("'", "\\'")


@unittest.skipUnless(os.path.exists(ART) and os.path.exists(BREAKS), "not inside the course repo")
class CourseCopiesTest(unittest.TestCase):
    def test_the_tile_drawings_match(self):
        ours = read(os.path.join(LABS, "klab", "ui", "art.js"))
        theirs = read(ART)
        self.assertEqual(ours[ours.index("window.KlabArt = (() => {") + len("window.KlabArt"):],
                         theirs[theirs.index("K.LabArt = (() => {") + len("K.LabArt"):])

    def test_the_break_screens_quote_each_tile_as_it_is(self):
        text = read(BREAKS)
        tiles = text[text.index("const TILES = {"):text.index("};", text.index("const TILES = {"))]
        for lab in catalog.LABS:
            if js(lab["id"]) not in tiles and ("%s: {" % lab["id"]) not in tiles:
                continue                                   # a lab the course doesn't stop for
            pub = catalog.public(lab)
            for field in ("label", "title", "line", "level", "art", "key"):
                if pub.get(field):
                    self.assertTrue("%s: %s" % (field, js(pub[field])) in tiles,
                                    "lab-breaks.js TILES: %s's %s differs from the catalog" % (lab["id"], field))
            self.assertTrue("time: %d," % pub["time"] in tiles, "lab-breaks.js TILES: %s's time" % lab["id"])
            for item in pub.get("find") or []:
                self.assertTrue(js(item) in tiles, "lab-breaks.js TILES: %s lacks %r" % (lab["id"], item))


if __name__ == "__main__":
    unittest.main()
