---
name: ion-gated-hinge-two-state-reference
description: The long form of ion-gated-hinge-two-state: the ion as a staple, three consequences, and the order to build one in.
listed: false
uses_tools: [coupling_plan, fold_design, metal_site, normal_modes, place_ion, switch_evidence]
evidence: ["web/agent-instructions.md as it stood on 19 Dec 2026 (moved here, not rewritten)", "owner chat 2026-11-30", "owner chat 2026-12-02"]
---
AN ION-GATED HINGE IS A CONDITIONAL CROSSLINK, NOT A TRIGGER

The archetype this tool was built for, and the one most often described wrongly.

An ion-gated hinge is ONE chain that is held closed while an ion is bound across
the hinge and free to open when it is not. The ion is a STAPLE: it sits in the
interface and holds the two lobes together by coordinating donors from BOTH of
them at once. It is not a trigger, not a signal and not allosteric -- nothing is
transmitted anywhere, nothing changes conformation in response to a message.
Take the staple out and what it was holding is no longer held. That is the whole
mechanism, and saying it that way tells you what to build and what to measure.

Three consequences. Each one kills a design that ignores it.

1.  **The donors must span the hinge.** Six oxygens all from one lobe coordinate
    beautifully and staple nothing: perfect bond-valence sum, textbook
    coordination number, holds two lobes together not at all. `metal_site` with
    `across` set to one lobe is the check and `across_split` is the number,
    which is why it leads that verdict. The campaign in the section above
    designed five donors spanning both domains and the prediction kept three,
    all on one domain. The staple was not there.

2.  **The site must not survive in the open state.** If the open conformation
    coordinates the ion just as well, the ion does not select the closed state
    and there is no gate -- you have built an ion-binding protein with a hinge,
    which is two facts and no mechanism. So the ion goes into the closed
    state's file ONLY, and the open state is asked for without it.

3.  **The sequence has to prefer closed-with-ion over open-without-ion.** That
    is now one job. The states go into the file clear of one another, and
    LigandMPNN conditions each residue on the ligand atoms nearest it, so an ion
    present only in the closed state makes that state holo and the open state
    apo in a single tied job -- with no weights at all:

        fold_design(states=[{"file": closed_with_ion}, {"file": open_no_ion}],
                    sequencer="ligandmpnn")

    That is a preference by CONTEXT instead of by coefficient, and it keeps the
    model that can see the ion. Prefer it for an ion site. A negative weight is
    the route when there is nothing bound to tell the states apart -- and it is
    refused with LigandMPNN, which takes no per-chain coefficient here.
    Either way `preference` is what says whether it worked.

The order to build it in, and nothing here is skippable:

    a backbone around the ion     RFdiffusionAA or RFdiffusion3, the two that
                                  can see a ligand while they draw
    the ion in the coordinates    place_ion, if the backbone came back without
                                  one. Nothing downstream can read a site that
                                  is not in the file
    the second state              SAMPLED, never typed. `mode: partial` with
                                  group_distance or group_rotation, aimed with
                                  the axis `normal_modes` gives as a hinge. A
                                  rotation you typed in is refused by
                                  fold_design now, and rightly
    one sequence, both states     fold_design as above
    did it prefer one             `preference` on every design: `realized` and
                                  `verdict`, not `margin`
    is the staple real            metal_site with `across`, on the PREDICTED
                                  closed state. On the designed file it
                                  measures your own input
    did it switch                 predict with the ion and without, then
                                  switch_evidence with a decoy
    how it would be TESTED        coupling_plan, before you write the report.
                                  Binding and motion passing separately is not
                                  coupling, and that is what the gates above
                                  measure

What you still cannot say: how tightly the ion binds. There is no affinity in
this build, so the geometry being right is the strongest claim available. Say
that, rather than letting a bond-valence sum stand in for a binding constant.
