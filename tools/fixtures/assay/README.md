Two real documents from the `simulations` repository's `python3 -m assay show RUN --contract`
(contract FORMAT 1): a heavy-restrained relax and a single-point energy of calmodulin (1CLL),
CPU, 20 December 2026. The folders of the machine they came from are replaced by `<simulations>`,
`<input>` and `<home>`; nothing else is edited.

They exist because a stand-in that invents the document is a stand-in that can be wrong about its
shape: the first one gave `findings` as strings, the real contract gives each as
`{"level", "text"}`, and the bridge passed both through until a real run crashed on it.
`tools/assay_stand_in.py` serves these, with only the paths, the run id, the settings and the
code revision replaced.
