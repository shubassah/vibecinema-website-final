import importlib, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
a=importlib.import_module("cache-service.analysis")
class Filtering(unittest.TestCase):
    def test_counts_and_neutral(self):
        samples=["The acting was fantastic 😂", "The acting was fantastic", "The story was awful 😭", "Acting was by the lead actor", "Acting bahut mast hai", "Music maybe okay", "😂❤️", "Wow", "यह कहानी बहुत अच्छी है"]
        def fake(texts):
            out=[]
            for t in texts:
                label,conf,reason=("Positive",.99,None)
                if "awful" in t: label="Negative"
                elif "lead actor" in t: label="Neutral"
                elif "mast" in t: label,conf,reason="Skipped",0,"hinglish"
                elif "maybe" in t: conf=.55
                out.append(dict(label=label,confidence=conf,reason=reason))
            return out
        original=a._model_scores;a._model_scores=fake
        try: result=a.analyze([dict(text=t,video_id="v1" if i<5 else "v2") for i,t in enumerate(samples)])
        finally:a._model_scores=original
        f=result["filtering"];print("Fixture counts:",f)
        self.assertEqual((f["received"],f["used"],f["removed"]),(9,2,7))
        self.assertEqual((f["positive"],f["negative"]),(1,1))
        self.assertEqual(f["removed_by_reason"]["neutral"],1)
        self.assertEqual(f["removed_by_reason"]["hinglish"],1)
        self.assertEqual(f["removed_by_reason"]["uncertain"],1)
        self.assertEqual(f["emoji_cleaned"],3)
        for b in [f,*result["aspects"].values(),*result["videos"].values()]:
            self.assertEqual(b["received"],b["used"]+b["removed"])
        self.assertEqual(result["positive_reviews"],["The acting was fantastic"])
        self.assertEqual(result["negative_reviews"],["The story was awful"])
    def test_neutral_not_negative(self):
        self.assertEqual(a._reason({"label":"Neutral","confidence":.999}),"neutral")
        self.assertEqual(a._reason({"label":"Positive","confidence":.5}),"uncertain")
        self.assertIsNone(a._reason({"label":"Negative","confidence":.9}))
    def test_no_score(self):
        r=a.analyze([{"text":"❤️"}]);self.assertIsNone(r["overall_positive_pct"]);self.assertEqual(r["comments_used"],0)
if __name__=="__main__":unittest.main()
