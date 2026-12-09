"""Fixed, repeatable image prompts used to compare provider behavior."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict


ROOT = Path(__file__).resolve().parents[1] / "assets"

PromptDifficulty = Literal["easy", "medium", "hard"]


class PromptCatalogEntry(TypedDict):
    id: str
    title: str
    dimension: str
    prompt: str
    difficulty: PromptDifficulty
    reference_count: int


@dataclass(frozen=True)
class BenchmarkPrompt:
    id: str
    title: str
    dimension: str
    prompt: str
    reference_files: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class FixedBenchmarkPrompt(BenchmarkPrompt):
    difficulty: PromptDifficulty


PROMPTS = (
    FixedBenchmarkPrompt("cinematic-scene", "Cinematic scene", "Composition & atmosphere", "A 16:9 cinematic storybook illustration of a lone explorer crossing a moonlit salt flat toward a colossal ruined observatory. A tiny warm lantern is the only orange accent. Low camera angle, distant thunderclouds, precise scale, ink and watercolor on parchment.", difficulty="easy"),
    FixedBenchmarkPrompt("character-action", "Character action", "Anatomy & action", "A children’s-book knight vaulting over a broken stone wall while protecting a small glowing fox. Full body visible, believable hands and legs, wind lifts the cape, widescreen composition, clear foreground/midground/background.", difficulty="medium"),
    FixedBenchmarkPrompt("spatial-relations", "Spatial relations", "Object binding", "A brass compass lies on a weathered map. A red feather is to the left of the compass, a glass vial is above it, and a folded blue note is below it. The objects do not overlap. Overhead 16:9 editorial photograph.", difficulty="easy"),
    FixedBenchmarkPrompt("counting", "Counting", "Counting & attributes", "A whimsical library scene containing exactly three teal owls: one perched on a ladder, one reading on a round table, and one flying near a stained-glass window. No other birds. Warm storybook ink illustration, 16:9.", difficulty="medium"),
    FixedBenchmarkPrompt("animal-handoff", "Animal handoff", "Human/animal contact", "A 16:9 editorial photograph in a sunny park. An adult park ranger wearing a tan jacket kneels on the left and offers a small red rubber ball from an open right palm. A golden retriever on the right gently takes the ball in its mouth. The ranger's left hand rests on the dog's shoulder. Show both full bodies, one ball only, natural hands, paws, and eye contact.", difficulty="medium"),
    FixedBenchmarkPrompt("dog-bicycle", "Dog and bicycle", "Animal/object interaction", "A warm 16:9 storybook illustration. A woman stands beside a blue bicycle and holds its handlebars with her left hand. Her black-and-white border collie sits beside the front wheel and carries a green canvas tote by one handle in its mouth. The bicycle remains upright; the tote does not touch the ground. Clear anatomy and believable contact points.", difficulty="medium"),
    FixedBenchmarkPrompt("horse-portrait", "Horse grooming", "People, animal & tool", "A 16:9 natural-light stable portrait. An adult rider in a navy coat stands on the horse's left side, brushing the horse's neck with a wooden grooming brush in the right hand while holding a coiled brown lead rope in the left hand. The calm chestnut horse faces right. The brush touches the neck, the rope is attached to the halter, and no extra people or horses appear.", difficulty="medium"),
    FixedBenchmarkPrompt("cat-teacup", "Cat and teacup", "Fine object interaction", "A cozy 16:9 cinematic still life with a person seated at a small round table. The person uses the right hand to lift a white teacup by its handle. A gray cat stands on a chair to the person's left and gently touches the saucer with one front paw. A teaspoon lies on the table to the right of the saucer. Keep hands, paw, cup, saucer, and spoon distinct and physically plausible.", difficulty="medium"),
    FixedBenchmarkPrompt("readable-sign", "Readable sign", "Typography", "A rainy 16:9 street scene in a colored children’s book. Above a tiny bookstore door, a hand-painted sign reads exactly: \"MOON & MOSS\". A smaller chalkboard reads exactly: \"Stories after sunset\". Keep both texts crisp and correctly spelled.", difficulty="medium"),
    FixedBenchmarkPrompt("map-card", "Map card", "Layout & labels", "A 16:9 fantasy map card, parchment and ink. A river runs from north to south, with a pine forest west of it and mountains east of it. Include exactly these labels: \"Whisperwood\", \"Silver Run\", and \"The Glass Peaks\". Elegant but legible lettering.", difficulty="medium"),
    FixedBenchmarkPrompt("reference-identity", "Character reference", "Identity preservation", "Use reference image 1 as the same knight character. Place that character on a cliff at sunrise, holding a lantern in the right hand. Preserve the helmet silhouette, armor colors, and storybook rendering; change the pose and background.", ("images/trace-knight-sword.png",), difficulty="medium"),
    FixedBenchmarkPrompt("reference-style", "Style reference", "Style transfer", "Use reference image 1 only for its luminous electric-blue energy style. Create a quiet 16:9 scene of an ancient observatory at night, with blue energy flowing around the dome; do not copy the reference subject or composition.", ("images/trace-energy-streams.png",), difficulty="medium"),
    FixedBenchmarkPrompt("multi-reference", "Reference composition", "Multi-image reasoning", "Use reference image 1 for the knight character and reference image 2 for the magical energy style. The knight stands in a dark forest clearing, holding a sword that emits that blue energy. Preserve the character’s identity and use the energy only on the sword and nearby mist.", ("images/trace-knight-sword.png", "images/trace-energy-streams.png"), difficulty="hard"),
    FixedBenchmarkPrompt("instruction-depth", "Instruction depth", "Prompt adherence", "A wide narrative illustration: a young astronomer in a green coat stands on the right third of a wooden bridge, looking left toward a floating city. In the foreground, two paper boats drift beneath the bridge. The city is far away and reflected in the river. Dawn light, restrained palette of indigo, moss green, and gold, colored-pencil children’s-book texture.", difficulty="hard"),
    FixedBenchmarkPrompt("dynamic-worm-angle", "Low-angle spiral ascent", "Dynamic perspective", "Extreme low-angle worm's-eye perspective looking upward through the hollow interior of a towering spiral stone stairwell. At the bottom foreground on the left, a hooded courier leans against the inner banister gazing upward. In the vertical midground void, an ornate iron chandelier hangs suspended in the exact center. Far above, an open domed skylight reveals a starry night sky, casting spiral staircase shadows down the stone walls. 16:9 cinematic illustration.", difficulty="hard"),
    FixedBenchmarkPrompt("tiered-spatial-placement", "Multi-tiered workshop layout", "Relative placement", "A split-level clockmaker's workshop in a 16:9 editorial interior shot. On the raised upper wooden mezzanine to the far left, an apprentice in a green apron solders miniature brass gears. Directly beneath the mezzanine on the lower stone floor, a sleeping calico cat rests inside an open cedar crate. In the center midground, an elderly master horologist stands behind a main workbench inspecting pendulum gears. To the immediate right of the master's bench, a polished copper kettle boils on an iron stove with gentle steam. Non-overlapping objects, distinct elevations, and coherent relative placement.", difficulty="hard"),
    FixedBenchmarkPrompt("aerial-chase-layout", "Bird's-eye rooftop chase", "Dynamic perspective", "A dramatic high-angle bird's-eye perspective looking steeply down from a cathedral spire onto rain-slicked slate rooftops. In the lower-left foreground, a rooftop runner in a dark cloak leaps across a narrow gap toward a lower parapet. In the upper-right midground, two guards with raised torches traverse a wide chimney ledge in pursuit. Far below in the street chasm between the buildings, a brightly lit merchant stall with a striped awning is positioned directly beneath the leap path. Deep vertical foreshortening, crisp spatial depth, 16:9 cinematic frame.", difficulty="hard"),
    FixedBenchmarkPrompt("depth-occlusion-stack", "Layered perspective depth", "Relative placement & depth", "A 16:9 widescreen composition with strict front-to-back spatial layering and relative occlusion. In the immediate right foreground, the out-of-focus stone pillar and ivy of an ancient pergola frame the shot. In the sharp midground on the left, an archer kneels with an unstrung bow resting horizontally across their knees, watching a path. Directly behind the archer in the midground center, a pack mule loaded with saddlebags stands facing away. In the deep background to the far right, a ruined fortress tower sits atop a misty ridge. Believable spatial distances, clear relative depth, and natural atmospheric perspective.", difficulty="hard"),
    FixedBenchmarkPrompt(
        "under-bed-flashlight",
        "Flashlight under the bed",
        "Low-light occlusion & object placement",
        "A photorealistic 16:9 first-person view through the eyes of someone with their cheek just above "
        "the floorboards, looking through the narrow gap under a bed toward the far baseboard. In the "
        "lower-left foreground, the viewer's left hand grips a small flashlight and aims its beam "
        "diagonally across the dusty planks. Just beyond the flashlight, an upside-down red toy car "
        "sits on the left with its wheels visible. "
        "At center, an open matchbox drawer holds exactly three loose buttons. On the right, a gray sock "
        "partly covers a brass key, leaving its teeth in the beam. "
        "The viewer's own right forearm enters from the lower-right foreground, with the hand reaching "
        "palm-down into the beam. The foreshortened thumb and index finger hover just short of the exposed "
        "key teeth, with a narrow shadow falling to the right of the hand. "
        "A blue glass marble sits in front of the far bed leg, and a yellow tennis ball peeks out from "
        "behind the leg. The leg casts a long shadow away from the flashlight. Show dust floating only "
        "in the beam, a scalloped bedspread silhouette across the top edge, and faint floor grain in the shadows.",
        difficulty="hard",
    ),
    FixedBenchmarkPrompt(
        "ice-rink-shoulder-slide",
        "Shoulder slide on ice",
        "Foreshortened anatomy & motion",
        "A 16:9 sports photograph from ice level, looking slightly along the path of an adult figure "
        "skater who has just fallen and is sliding sideways toward the lower left. The skater's left shoulder "
        "and upper arm skim the ice, their chin is tucked with their head clear of the surface, and their "
        "left forearm is folded across their chest. Their right arm reaches toward the camera, open glove "
        "hovering just above the ice. Their right knee is bent and lifted while their left leg extends back "
        "along the slide, both skate blades clear of the surface. Keep the whole body in frame with clear "
        "foreshortening and distinct limbs. Ice crystals fan out behind the point of contact, and a red rink "
        "marking continues beneath the skater. A second skater in a yellow jacket brakes near the boards in "
        "the distance, with a faint reflection in the polished ice.",
        difficulty="hard",
    ),
)


def prompt_catalog() -> list[PromptCatalogEntry]:
    return [
        {
            "id": item.id,
            "title": item.title,
            "dimension": item.dimension,
            "prompt": item.prompt,
            "difficulty": item.difficulty,
            "reference_count": len(item.reference_files),
        }
        for item in PROMPTS
    ]


def get_prompt(prompt_id: str) -> FixedBenchmarkPrompt:
    for item in PROMPTS:
        if item.id == prompt_id:
            return item
    raise KeyError(prompt_id)
