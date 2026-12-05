import importlib.util, pathlib, unittest
p=pathlib.Path(__file__).parents[1]/"app"/"stickfix.py"
s=importlib.util.spec_from_file_location("stickfix",p); m=importlib.util.module_from_spec(s); s.loader.exec_module(m)
class Tests(unittest.TestCase):
 def test_midpoint(self): self.assertAlmostEqual(m.normalise(127.5,0,255),0)
 def test_edges(self): self.assertAlmostEqual(m.normalise(0,0,255),-1); self.assertAlmostEqual(m.normalise(255,0,255),1)
 def test_clamp(self): self.assertAlmostEqual(m.normalise(300,0,255),1)
 def test_zero_offset(self): self.assertAlmostEqual(m.centre_offset_percent([0,0],[0,0]),0)
 def test_radial_offset(self): self.assertAlmostEqual(m.centre_offset_percent([.1,.1],[0,0]),10)
 def test_cap(self): self.assertAlmostEqual(m.centre_offset_percent([1],[1]),100)
if __name__=="__main__": unittest.main()
