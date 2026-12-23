# Changelog

## Unreleased

### Fixed (results change)
- **Kα2 stripping:** the one-pass Rachinger recursion is now refined as a linear system, using a centred 8-point interpolation of the corrected pattern.
  - Before, where the Kα2 offset was under about 3 sample steps (low angles, coarse steps), the recursion had to extrapolate. It left 0.1–0.3 % of the peak height behind each line and about 0.3 % in Scherrer widths.
  - The residue is now below 0.1 % even at 5 points per FWHM.
- **Baseline beyond the outermost anchors:** the baseline now continues the line of the nearest segment instead of being held flat. A flat hold was wrong for a sloped baseline. The app's default anchors, the two end points, are unaffected.
- **`moving_average`:** it averages over the points that exist at the ends. Before, zero padding pulled a constant signal down over half a window.

### Changed: clear errors instead of plausible-looking numbers
Each of these now raises a ValueError naming the problem.
- **Peak detection and derivatives:** x and y of different lengths, an unsorted or constant axis, or NaN/inf values. The file readers already drop non-finite rows, so only API use is affected.
- **Mode:** an unknown mode. Letter case is now ignored, so "Transmittance" works.
- **FWHM:** an index that is not a band maximum.
- **Baseline anchors:** anchors outside the data, or anchors that fall on the same point.
- **ATR correction:** an unknown crystal, or an angle outside 0–90°.
- **Bragg, d, Q:** a wavelength ≤ 0, order < 1, 2θ outside (0, 180] or d ≤ 0.
- **Scherrer:** FWHM ≤ 0 or 2θ outside (0, 180).
- **Williamson-Hall:** NaN or non-positive widths, or identical angles.
- **Crystallinity:** reversed region limits.
- **Cubic indexing:** a NaN peak. An empty list now returns no candidates.
- **Matching and pattern correlation:** a non-positive tolerance or an unknown method; x/y of different lengths.

### Tests
- No skips or xfails remain.
- Noise-property sweep tests are generated only at noisy levels.
- The licensing tests find labkit in `Shared Libraries`.

## 3.5.0 (2026-12-23)

Checked against downloaded reference data (NIST, Zenodo FTIR-Plastics, LaB6 SRM 660c, SRM 2686a, In2O3 and others) and a known-answer test suite of about 6,000 seeded cases. See `tests/test_online_reference_data.py`, `tests/test_known_truth_sweep.py` and `tests/test_library_benchmark.py`.

**Library matching (results change):**
- Held-out, label-checked FTIR-Plastics spectra (odd sample numbers; tuned on even ones):
  - 4 cm⁻¹: right first answer 89.2 % → 97.8 %; confidently wrong 9.4 % → 1.8 %.
  - 8 cm⁻¹: right first answer 84.0 % → 92.2 %; confidently wrong 15.2 % → 7.0 %.
  - Genuine polystyrene ranked first: 1 of 28 → 28 of 28.
- **Intensity pattern:** the score now checks that observed relative band heights fit the database's strong/medium/weak labels (separates polystyrene from SEBS and SBR, which share its bands).
- **Water vapour:** narrow weak lines at the NIST water-vapour positions are recognised as vapour when at least four are present, so polyethylene no longer loses to amide/ester materials.
- **Chance test:** a material that explains the strongest peaks is no longer penalised because many weak peaks are present.
- **Noise-level matches:** a material's strong band matched only by a noise-level peak earns little credit.
- **Database 4.6:** polystyrene 748–756 cm⁻¹ window widened (ATR/bulk spectra put it at 748–749); four polypropylene intensity labels corrected. Evidence in the database changelog.

**Peak detection and fitting (results change):**
- **Noise floor** raised from 5σ (FTIR) and 7σ (XRD) to 8σ: at 5σ almost every pure-noise spectrum produced false peaks. XRD keeps 7σ for its local check beside a peak, whose noise estimate includes the peak's own slope.
- **Peak fit start values** come from the data (smoothed top and half-height width) rather than the clicked position. Fits clicked up to 2 FWHM off the band now converge to it.
- An unknown fit-shape name is refused instead of silently fitting a Gaussian; NaN points in the fit window are skipped.

**XRD (results change):**
- **Kα2 stripping** interpolates with a 4-point cubic instead of linearly: the residue left behind a sharp line falls from up to 1.4 % to about 0.3 % of its height (to ~0.01 % for lines sampled at 10+ points per FWHM). Repeated 2θ values are averaged, a NaN no longer spreads through the rest of the pattern, and swapped wavelengths or a ratio outside [0, 1) are refused.
- **Cubic indexing:** every (hkl) for each N is kept (26 = 510 or 431), the reported lattice is the most centred consistent one, other cells that fit are listed, and a 2θ zero shift is searched. In2O3 now indexes as body-centred with the right cell.

**Files:**
- JCAMP-DX files with several blocks (for example absorbance plus a refractive-index block) load the spectrum block and list the others.
- `.xye` files load.

## 3.4.0

**Corrections (results change):**
- **Linear baseline:** the **Baseline correct (linear)** button gave a wrong baseline on spectra stored from high to low wavenumber, which is the usual FTIR export order. Re-run it on such spectra.
- **First derivative:** its sign was inverted on spectra stored from high to low wavenumber. The second derivative was not affected.
- **Fitted peak areas** now cover the whole fitted profile. Lorentzian areas were about 10 % low, because only the part inside the fit window was counted; pseudo-Voigt areas were low in proportion to η. The window-only area is still stored as `area_in_window`. Fits also carry 1σ errors.

**Files:**
- UTF-16 and UTF-8 exports with a byte-order mark now load.
- Empty and binary files are refused with a clear message.
- A data row with more values than the others is refused, with its line number. It used to become a stray data point.
- NaN or inf rows are dropped and reported, instead of silently cutting the file to its longest clean block.
- A warning appears when extra columns or other numeric blocks are ignored.
- Files over 512 MB are refused.
- Broken or entity-bomb .xrdml files give a clear error.
- JCAMP-DX:
  - DIF-compressed files with the standard Y-check value now load.
  - FIRSTX is read correctly when XFACTOR ≠ 1.
  - Micrometre and nanometre axes are converted to cm⁻¹.

**New (Tools menu; see README):**
- Global constrained and robust peak fitting with 1σ errors and a 2σ band drawn on the plot (Ctrl+G).
- Peak-list CSVs get a `.provenance.json` beside them.
- Peak assignments with undo (Ctrl+Shift+A).
- Processing recipes and batch runs with a provenance file (Ctrl+B).
- An FTIR **validation laboratory** for your own measured spectra of known materials: accuracy with a 95 % interval, confusion matrix, precision and recall, false-positive warnings, and tolerance and peak-shift sensitivity.
- XRD:
  - calibration from certificate d-values you enter;
  - Scherrer uncertainty with instrument broadening;
  - amorphous-halo and preferred-orientation warnings;
  - cubic indexing candidates;
  - cross-check against your own licensed phase cards;
  - `.xye` export for refinement programs.
- A sample **evidence report** that puts FTIR and XRD side by side (Ctrl+Shift+R).
- A colour-blind-safe palette and Preferences (Ctrl+,).
- The status bar shows the cursor value and the d-spacing.
- Very long curves are thinned for drawing only.

**Fixes from an independent code review (Codex):**
- JCAMP-DX:
  - each data line's X value is now checked against its point, so a corrupt line is refused;
  - XYPOINTS files with an XFACTOR load correctly, and data at the wrong position are refused;
  - repeat counts of two or more digits decode correctly.
- Text files: when a header names the columns, every row must have that many values. Rows shorter than the rest are now refused too.
- Derivatives on unevenly spaced axes, such as a micrometre file converted to cm⁻¹ or a file with dropped rows, use local fits on the real x values. The processing log says which method was used.
- XRD calibration with sample displacement refuses peaks at a single angle, and warns when the angles cover too narrow a range.

**Under the hood:**
- Shared labkit 1.2.0.
- 133 new tests, 303 in total. The GUI test file runs in under a minute instead of 27.
- `docs/EQUATION_REGRESSION_REPORT.md` gives the worked numbers for every equation.


## 3.3.1

- **Foldable left column:** every card has a ▾/▸ toggle (or click its title); the app remembers what you folded. Calculations, Tools and Files & session start folded, so the column is far shorter.
- **Cancel** for background jobs (database matching, mixture screening, peak fitting): a Cancel button under the plot gives control back at once; the job's late result is discarded.

## 3.3.0

- **Figures in the lab's house style (Figure Studio's):** the "Review" palette and Figure Studio's Light/Dark colours, DejaVu Sans with bold axis titles and tick labels, an open frame, outward ticks, a horizontal grid only and a frameless legend — on screen and in every PNG/SVG/PDF export.
- **Accessibility (WCAG 2.2 AA), from a UX/accessibility review:**
  - Visible keyboard focus on buttons, inputs, check boxes, radio buttons and table items.
  - Input and check-box outlines that meet 3:1 contrast.
  - Accent-coloured text (selected tabs, link-style buttons) at 4.5:1 or better in both themes.
  - Readable section headings in the side bar.
  - Labels tied to their inputs (Alt+letter focuses the field; screen readers announce it).
- **Peaks from the keyboard:** type a wavenumber and press Add (or Enter) to add a peak; select a peak in the Peaks table and press Delete to remove it.
- **Dialogs keep your input:** a mistake (e.g. crystallinity regions that are not "18-24") is shown in the dialog, which stays open with the field selected.
- **XRD:** crystallinity regions in the house colours, with visible edges.
- **ⓘ buttons** say what they explain (tooltip and screen-reader name).
- **FTIR:** dark-theme band markers in Review colours that keep 5:1 on the dark plot.
- **Keyboard:** Esc ends peak picking wherever the focus is; Tab leaves tables instead of cycling inside them; the plot toolbar (zoom, pan, save) is reachable with Tab; every caption is tied to its input on every page.
- **Every dialog checks its numbers** before closing and keeps your input on a mistake.
- **Cards numbered in order** (1 Processing … 6 Calculations); XRD's "Sensitivity" is now "Minimum peak size (higher = fewer)", as on the FTIR page.
- Revert, Clear peaks and Remove say "Ctrl+Z to undo"; the peak-entry box follows the spectrum's range.

## 3.2.0

From user testing, then five independent reviews (spectroscopy, usability, state and undo, edge cases, references) and a Codex review; every finding was reproduced before it was fixed.

- **Normalization:**
  - Applying normalization again, or with another method, replaces the previous one instead of stacking on it.
  - **Remove normalization** restores the curve before normalizing. Later steps are kept, and it still works after reloading a saved session.
  - An "Applied:" line lists the processing in effect.
  - When the spectrum is normalized, the y axis says so (the curve itself keeps its shape).
  - Normalizing %T data now asks first.
  - Flat or all-zero data gives an error instead of an all-NaN spectrum.
- **Peaks by hand:**
  - **Pick peaks on the graph**: left-click adds a peak, right-click removes one, Esc stops.
  - A click snaps to a real maximum within 10 cm⁻¹, found on a lightly smoothed copy so noise does not pull it off-centre. Otherwise it stays where you clicked, marked as a shoulder.
  - The zoom is kept while picking.
  - Hand-picked peaks get an open circle and a Source column, also in the PDF.
  - Detect peaks asks whether to keep them.
  - The report records how the peaks were made.
- **Detection:**
  - "Sensitivity" is renamed **Minimum peak size (higher = fewer)**.
  - New: **Minimum separation** in cm⁻¹, and **Keep at most** N peaks.
  - In %T mode, peak heights and widths are measured on absorbance.
  - The second-derivative detector no longer reports peaks between side lobes.
- **Check a suspected material:**
  - Pick any of the 237 cards: its bands are drawn on your spectrum and marked found / not found as you add peaks.
  - The card stays on screen when peaks change.
  - Bands outside your data are not drawn.
  - IR-inactive materials are explained.
- **More reference cards (database 4.5, 293 materials):**
  - 56 new cards: 40 metal oxides, hydroxides, battery oxides and spinel ferrites (Co3O4, NiCo2O4, Mn3O4, Mn2O3, Cu2O, hematite, magnetite, maghemite, goethite, α/β-Ni(OH)2, Co(OH)2, NiFe-LDH, anatase, rutile, In2O3, β-Ga2O3, Y2O3, La2O3, Nb2O5, Gd2O3, m-HfO2, SrTiO3, α/γ-Al2O3, boehmite, gibbsite, brucite, LiCoO2, LiMn2O4, NMC111, LiNi0.5Mn1.5O4 (ordered and disordered), Li4Ti5O12, Li2MnO3, and Zn/Co/Ni/Mn/Cu ferrites) and 16 polymers (α- and β-PVDF, PVDF-HFP, polythiophene, P3HT, PSS-Na, branched PEI, polybutadiene, LDPE, PBAT, PHBV, chitosan, sodium alginate, P4VP, polydopamine, SEBS).
  - Each band was read from Crossref-checked sources; the evidence per band is in docs/FTIR_DATABASE_ADDITIONS.md. Low-confidence cards show a "verify" warning.
  - The "Check a suspected material" list can be browsed by group: polymers, metal oxides & hydroxides, hydrogels, salts, minerals, organics, elements.
  - The Excel report has a References sheet, and Library › Reference database shows the selected card's references.
- **References:**
  - Each card shows its full citations, in the evidence panel, Copy evidence, the PDF and the reference-bands CSV.
  - The 24 cards that cited only "IR literature" now cite checked papers (22). Dextran and grey selenium keep the general tables, with a note.
  - The PDF uses a Unicode font.
- **Database 4.4 corrections:**
  - PLA 921 cm⁻¹ crystalline band added (955 cm⁻¹ is amorphous).
  - PVA 1141 cm⁻¹ crystallinity band.
  - Gypsum ν₁ moved to 1005 cm⁻¹, and the ν₂ band relabelled.
  - NaHCO₃ 835 cm⁻¹ band added; the 3430 cm⁻¹ band is relabelled as adsorbed water.
  - Graphite, MoS₂ and Si IR-active modes.
  - h-BN range widened; six hydrogel ranges widened to their sources.
  - The audit tool now rejects any reference that does not resolve.
- **Fixes:**
  - Baseline correction keeps an earlier ATR correction.
  - A verdict can no longer land on the wrong spectrum.
  - Background results are discarded after any peak edit.
  - Peak widths are correct on uneven grids.
  - A double-click no longer acts twice.

## 3.1.0

- FTIR matching uses weighted evidence. Bands count by strength. The score combines forward and reverse coverage and estimates the chance of a coincidental match. Each match gets a tier: Strong, Moderate, Weak or Poor.
- Materials that a peak list cannot tell apart ("look-alikes") are shown next to a strong match.
- Reference database 4.3:
  - 237 materials with provenance;
  - additions from online sources are marked where they still need checking against a measured spectrum;
  - `tools/audit_ftir_database.py` checks structure and citations.
- XRD:
  - Kα2 stripping;
  - instrumental broadening correction (Caglioti U, V, W);
  - Williamson–Hall standard errors;
  - peak detection against the local noise.
- Windows build on GitHub Actions: the installer and portable zip are downloadable from each run.
- Details: `docs/FTIR_MATCHING_PLAN.md`, `docs/XRD_REVIEW.md`, `docs/FTIR_DATABASE_AUDIT.md`.
