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
 def test_deadzone_removes_centre_offset(self):
  self.assertEqual(m.radial_deadzone(.12, 0, .12, 0, .05), (0.0, 0.0))
 def test_deadzone_rescales_outside(self):
  x,y=m.radial_deadzone(.5,0,0,0,.1)
  self.assertAlmostEqual(x, 1/3); self.assertAlmostEqual(y,0)
 def test_deadzone_preserves_direction(self):
  x,y=m.radial_deadzone(.6,.8,0,0,.2)
  self.assertAlmostEqual(x/y, .75)
 def test_denormalise_endpoints(self):
  self.assertEqual(m.denormalise(-1,0,255),0); self.assertEqual(m.denormalise(1,0,255),255)
 def test_denormalise_midpoint(self): self.assertEqual(m.denormalise(0,0,255),128)
if __name__=="__main__": unittest.main()
