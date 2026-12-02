// What a structure's cheapest motions are, and how hard it fights a motion you
// name.
//
// This is the third landscape, and like the other two it is named by its
// coordinate rather than by its energy function. `landscape.js` turns one rigid
// part against another and the coordinate is an angle. `opening.js` takes one
// chain apart and the coordinate is which piece came off. Here nothing is rigid
// and nothing comes off: the coordinate is a *direction in which every atom
// moves at once*, and the question is which of those directions are cheap.
//
// The model is the anisotropic network model (Atilgan et al., Biophys J 2001):
// one node per residue at its Cα, a Hookean spring of equal stiffness between
// every pair within a cutoff, and nothing else. No chemistry, no side chains,
// no solvent, no torsions. Its one virtue is that it is the cheapest model that
// is *directional* -- it says which way a thing bends, not merely how much --
// and the lowest few of its modes reproduce the large collective motions real
// proteins make with an accuracy that has been checked against thousands of
// structure pairs. That is the whole claim. It is not a force field, its
// eigenvalues are in γ/Å² with γ unset, and a frequency from it is a ratio to
// the other modes of the same structure and nothing more.
//
// Why it is here. A mechanism is specified by a motion, and until now nothing
// in proteinCAD could answer "does this part even bend where I need it to"
// except by designing it, folding it and scanning it. Two questions this does
// answer directly:
//
//   * **Where does it hinge?** The lowest modes of a two-domain protein are
//     its domain motions, and the residues that barely move in them are the
//     pivot. `lowestModes` reports them, which is where a joint goes.
//
//   * **How hard does it fight the motion I want?** `motionCost` is exact
//     rather than approximate -- half uᵀHu for any displacement field u you
//     hand it, one pass over the springs, no eigenproblem at all. Asking it for
//     a rigid slide of the rotor along the axis and then for a rigid turn about
//     the same axis is the question "is this joint prismatic or revolute",
//     answered in one number each.
//
// Pure arithmetic, no three.js and no node built-ins, like the rest of core/:
// it runs in the browser, in node under tools/check.mjs, and in the agent
// through web/src/agent/core.js. There is no Python mirror and does not need to
// be one -- the server-side agent reaches this through node, the same way it
// reaches the crop and the contig builder.

import { Kind } from './structure.js';
import { SpatialGrid } from './grid.js';
import { jacobiEigen } from './landscape.js';

/**
 * Cutoff for a Cα network, Angstroms.
 *
 * 15 is the upper end of the range the method was published with (13-15 for
 * Cα-only networks) and is the usual choice, because below about 12 the network
 * starts to disconnect on loops and the lowest modes become local flapping
 * rather than domain motion.
 */
export const CUTOFF = 15;

/**
 * Spring constant, the same for every pair.
 *
 * One, deliberately: a uniform γ means every eigenvalue is a multiple of an
 * unknown constant, and the honest reading of the output is ratios -- this mode
 * is nine times stiffer than that one. Fitting γ to anything would put a unit
 * on the output that the model has not earned.
 */
export const GAMMA = 1;

/** Past this the dense step is slower than it is worth; say so rather than hang. */
export const MAX_NODES = 6000;

/**
 * The most Lanczos steps that will be taken, however many are asked for.
 *
 * The matrix-vector products are cheap and scale linearly; the dense step at
 * the end does not. `jacobiEigen` picks the largest off-diagonal element at
 * every rotation, which costs O(m²) a rotation and O(m⁴) a solve -- 80 steps
 * take 30 ms, 150 take 550, and 300 would take a minute. 140 is where that
 * curve is still worth paying.
 *
 * Hitting it is not silent: a mode the subspace was too small to resolve comes
 * back with `converged: false` and a residual to read it by, rather than as a
 * number that looks like the others.
 */
export const MAX_ITERATIONS = 140;

export class ModesError extends Error {}

/* --------------------------------------------------------------- the network */

/**
 * One node per polymer residue, and a spring between every pair within `cutoff`.
 *
 * The representative atom is the Cα for a protein residue and the phosphorus
 * (or C4') for a nucleotide, because those are the atoms the method was
 * parameterised on. A residue carrying neither -- a ligand, a water, a residue
 * whose backbone is missing from the deposition -- is not a node: it has no
 * place in a Cα network, and silently putting its first atom in would move
 * springs to a position that means something else.
 *
 * `matrices` is the per-chain world transform, so a structure the user has
 * moved is analysed where it sits rather than where the file put it. Same
 * convention as `splitComponents`: a flat column-major 4x4 per chain index.
 */
export function elasticNetwork(structure, options = {}) {
  const {
    chains = null, residues = null, cutoff = CUTOFF, gamma = GAMMA, matrices = null,
  } = options;
  if (!(cutoff > 0)) throw new ModesError('the cutoff has to be a positive distance');
  if (!(gamma > 0)) throw new ModesError('the spring constant has to be positive');

  // Two ways to say which part of the structure the network covers, because
  // not every part worth analysing is a chain. A latch caged against the core
  // of a single-chain bundle is residues 100-130 of chain A, and a tool that
  // can only be given chain ids cannot be asked about it at all.
  const wanted = chains && chains.length ? new Set(chains) : null;
  const onlyResidues = residues ? new Set(residues) : null;
  const xs = [];
  const ys = [];
  const zs = [];
  const labels = [];
  const chainOf = [];
  const residueOf = [];

  for (let index = 0; index < structure.residues.length; index++) {
    const residue = structure.residues[index];
    if (residue.kind !== Kind.PROTEIN && residue.kind !== Kind.NUCLEIC) continue;
    const chain = structure.chains[residue.chainIndex];
    const id = chain ? chain.id : '?';
    if (wanted && !wanted.has(id)) continue;
    if (onlyResidues && !onlyResidues.has(index)) continue;

    let atom = residue.kind === Kind.PROTEIN
      ? (residue.ca !== undefined && residue.ca >= 0 ? residue.ca : -1)
      : -1;
    if (atom < 0) {
      for (const name of residue.kind === Kind.PROTEIN ? ['CA'] : ['P', "C4'"]) {
        atom = structure.atomInResidue(residue, name);
        if (atom >= 0) break;
      }
    }
    if (atom < 0) continue;

    const matrix = matrices ? matrices[residue.chainIndex] : null;
    const x = structure.x[atom];
    const y = structure.y[atom];
    const z = structure.z[atom];
    if (matrix) {
      xs.push(matrix[0] * x + matrix[4] * y + matrix[8] * z + matrix[12]);
      ys.push(matrix[1] * x + matrix[5] * y + matrix[9] * z + matrix[13]);
      zs.push(matrix[2] * x + matrix[6] * y + matrix[10] * z + matrix[14]);
    } else {
      xs.push(x); ys.push(y); zs.push(z);
    }
    labels.push(`${id}${residue.seq}`);
    chainOf.push(id);
    residueOf.push(index);
  }

  const count = xs.length;
  if (count < 4) {
    const where = wanted ? `chains ${[...wanted].join(', ')} have`
      : (onlyResidues ? 'the residues named have' : 'this structure has');
    throw new ModesError(`${where} ${count} residues with a backbone atom in them, which `
      + 'is not enough to build a network from');
  }
  if (count > MAX_NODES) {
    throw new ModesError(`${count} residues is past the ${MAX_NODES} this can analyse. `
      + 'Name the chains you care about -- a rotor rather than a whole motor -- and the '
      + 'modes of that part are a different and usually better question anyway.');
  }

  const x = Float64Array.from(xs);
  const y = Float64Array.from(ys);
  const z = Float64Array.from(zs);

  // Pairs within the cutoff, found on a grid rather than by sweeping N^2: a
  // 6000-node network is 18 million pairs to test and about 300,000 to keep.
  const indices = Array.from({ length: count }, (_, i) => i);
  const grid = new SpatialGrid(x, y, z, indices, Math.max(cutoff, 3.2));
  const pairI = [];
  const pairJ = [];
  const pairK = [];
  const degree = new Int32Array(count);
  const cutoff2 = cutoff * cutoff;
  for (let i = 0; i < count; i++) {
    grid.near(x[i], y[i], z[i], cutoff, (j) => {
      if (j <= i) return;  // each pair once
      const dx = x[j] - x[i];
      const dy = y[j] - y[i];
      const dz = z[j] - z[i];
      const d2 = dx * dx + dy * dy + dz * dz;
      if (d2 > cutoff2 || d2 < 1e-9) return;
      pairI.push(i);
      pairJ.push(j);
      // The ANM superelement is -(γ/d²) * outer(r, r). The 1/d² is what makes
      // the spring stiffness independent of how far apart the pair is: it
      // cancels the two factors of d that outer(r, r) carries.
      pairK.push(gamma / d2);
      degree[i]++;
      degree[j]++;
    });
  }

  // A node with no neighbours is a free particle and contributes three more
  // zero modes, which would be returned as the softest motions in the
  // structure and are nothing of the kind.
  const loose = [];
  for (let i = 0; i < count; i++) if (!degree[i]) loose.push(labels[i]);
  if (loose.length) {
    throw new ModesError(`${loose.length} residue${loose.length > 1 ? 's' : ''} `
      + `(${loose.slice(0, 6).join(', ')}${loose.length > 6 ? ', …' : ''}) have no neighbour `
      + `within ${cutoff} Å, so they are free particles rather than part of the network. `
      + 'Widen the cutoff, or drop the chain they are in.');
  }

  // And the same failure one level up: a network in two pieces has twelve zero
  // modes rather than six, and the extra six are the two pieces drifting apart.
  // They are the *smallest* eigenvalues, so they are exactly what a search for
  // the softest motions returns -- a ring of subunits too far apart to touch
  // would be reported as having a wonderfully soft lowest mode, which is the
  // two halves of it falling off each other. Caught here because by the time it
  // is an eigenvalue it looks like a result.
  const pieces = components(count, pairI, pairJ);
  if (pieces.length > 1) {
    const described = pieces.slice(0, 4).map((members) => {
      const ids = [...new Set(members.map((i) => chainOf[i]))];
      return `${members.length} residues in ${ids.length > 3
        ? `${ids.slice(0, 3).join(', ')} and ${ids.length - 3} more` : ids.join(', ')}`;
    });
    throw new ModesError(`this network falls into ${pieces.length} pieces that do not touch `
      + `at ${cutoff} Å (${described.join('; ')}${pieces.length > 4 ? '; …' : ''}). Its `
      + 'lowest modes would be those pieces drifting apart rather than anything bending. '
      + 'Widen the cutoff if they are meant to be in contact, or analyse one piece at a '
      + 'time with `chains`.');
  }

  return {
    count,
    x, y, z,
    labels,
    chainOf,
    residueOf,
    // Which node a residue became, for naming a moving part by residue rather
    // than by chain. Residues with no backbone atom are not nodes and are
    // simply absent, which is what callers have to handle.
    nodeOfResidue: new Map(residueOf.map((residue, node) => [residue, node])),
    cutoff,
    gamma,
    pairs: {
      count: pairI.length,
      i: Int32Array.from(pairI),
      j: Int32Array.from(pairJ),
      k: Float64Array.from(pairK),
    },
    degree,
  };
}

/**
 * H · v, without ever building H.
 *
 * The Hessian of a 6000-node network is 18,000 square -- 2.6 GB of doubles --
 * and every algorithm here needs only its product with a vector, which is one
 * pass over the springs. So it is never built.
 *
 * Per pair, with r the separation and u the relative displacement:
 *     force on i  =  +k (r·u) r        force on j  =  -k (r·u) r
 * which is the gradient of ½k (r·u)²/|r|² -- the energy of stretching that one
 * spring along its own direction. Motion perpendicular to a spring costs
 * nothing, and that is the whole of what makes the model anisotropic.
 */
export function hessianProduct(network, v, out = new Float64Array(network.count * 3)) {
  const { x, y, z, pairs } = network;
  out.fill(0);
  for (let p = 0; p < pairs.count; p++) {
    const i = pairs.i[p];
    const j = pairs.j[p];
    const k = pairs.k[p];
    const rx = x[j] - x[i];
    const ry = y[j] - y[i];
    const rz = z[j] - z[i];
    const ux = v[j * 3] - v[i * 3];
    const uy = v[j * 3 + 1] - v[i * 3 + 1];
    const uz = v[j * 3 + 2] - v[i * 3 + 2];
    const scale = k * (rx * ux + ry * uy + rz * uz);
    const fx = scale * rx;
    const fy = scale * ry;
    const fz = scale * rz;
    out[i * 3] -= fx; out[i * 3 + 1] -= fy; out[i * 3 + 2] -= fz;
    out[j * 3] += fx; out[j * 3 + 1] += fy; out[j * 3 + 2] += fz;
  }
  return out;
}

/**
 * The elastic energy of a displacement field: ½ uᵀHu, exactly.
 *
 * No eigenproblem, no approximation, one pass over the springs -- and it is the
 * most directly useful thing in this file. Hand it the motion a design is
 * supposed to make and it says what that motion costs; hand it the motion it is
 * supposed to resist and it says the same. The cost of a rigid-body motion of
 * the whole network is zero to floating point, which is the test that the sign
 * conventions above are right.
 *
 * In γ·Å² per unit of whatever `u` is scaled in, so normalise `u` (or use
 * `motionCost`, which does) before comparing two of them.
 */
export function elasticEnergy(network, u) {
  const { x, y, z, pairs } = network;
  let total = 0;
  for (let p = 0; p < pairs.count; p++) {
    const i = pairs.i[p];
    const j = pairs.j[p];
    const rx = x[j] - x[i];
    const ry = y[j] - y[i];
    const rz = z[j] - z[i];
    const ux = u[j * 3] - u[i * 3];
    const uy = u[j * 3 + 1] - u[i * 3 + 1];
    const uz = u[j * 3 + 2] - u[i * 3 + 2];
    const along = rx * ux + ry * uy + rz * uz;
    total += pairs.k[p] * along * along;
  }
  return 0.5 * total;
}

/**
 * The energy of a named motion, per unit of mean displacement.
 *
 * `elasticEnergy` depends on how big the motion is as well as on its shape,
 * which makes two of them incomparable unless somebody normalised. This
 * normalises: the field is scaled to unit length first, so the number is the
 * energy of a motion whose root-mean-square displacement is 1/√N Å, and two
 * motions of the same network can be put side by side.
 */
export function motionCost(network, u) {
  const unit = normalised(u);
  return unit ? elasticEnergy(network, unit) : 0;
}

/* --------------------------------------------- the motions worth asking about */

/**
 * A rigid-body motion of part of the network, as a displacement field.
 *
 * This is the primitive that turns a joint into a number. A revolute joint is a
 * pair of parts that can turn about an axis without stretching anything; a
 * prismatic one slides along it. So build the slide and the turn, cost each,
 * and the two numbers say which of those -- if either -- this assembly is.
 *
 *   kind     'slide' translates the named chains along the axis;
 *            'turn' rotates them about it (infinitesimally, which is what a
 *            normal mode is: the field is ω × (r - point), not a finite
 *            rotation)
 *
 * Only the named chains move, which is the point: a rigid motion of everything
 * costs nothing, and what is being measured is the cost of moving one part
 * against the rest.
 */
export function rigidMotion(network, chains, axis, kind = 'slide') {
  const moving = new Set(chains || []);
  if (!moving.size) throw new ModesError('say which chains move (`chains`)');
  const unknown = [...moving].filter((id) => !network.chainOf.includes(id));
  if (unknown.length) {
    throw new ModesError(`this network has no chain ${unknown.join(', ')}. It has `
      + `${[...new Set(network.chainOf)].join(', ')}.`);
  }
  const nodes = [];
  for (let i = 0; i < network.count; i++) if (moving.has(network.chainOf[i])) nodes.push(i);
  return motionOfNodes(network, nodes, axis, kind);
}

/**
 * The same, for a part named by its nodes rather than by its chains.
 *
 * Which is the general case: a latch caged against the core of a single-chain
 * bundle is a stretch of residues, not a chain, and the whole question about it
 * -- does it come off, and how cheaply -- cannot be put in terms of chain ids.
 *
 * Three motions, and the third is the one a latch has:
 *
 *   slide   translate along the axis. A prismatic joint's coordinate
 *   turn    rotate about it (infinitesimally -- ω × r, which is what a normal
 *           mode is, not a finite rotation). A revolute joint's
 *   open     translate straight away from whatever is not moving, along the
 *           line between the two centroids. No axis needed, and it is the
 *           coordinate of a part that is supposed to come off rather than to
 *           run in a bearing
 */
export function motionOfNodes(network, nodes, axis, kind = 'slide') {
  const moving = nodes instanceof Set ? nodes : new Set(nodes);
  if (!moving.size) throw new ModesError('no nodes to move');
  // Moving everything is allowed and costs nothing, which is a theorem worth
  // being able to test rather than an error. Refusing it as a *joint* is the
  // caller's business, because it is only meaningless as an answer to "what
  // does this part cost against the rest" -- and only `open`, which needs two
  // centroids, cannot be built at all.
  if (kind !== 'slide' && kind !== 'turn' && kind !== 'open') {
    throw new ModesError(`\`${kind}\` is not a motion: ask for 'slide', 'turn' or 'open'`);
  }

  let direction = unitVector(axis && axis.direction ? axis.direction : [0, 0, 1]);
  const point = (axis && axis.point) || [0, 0, 0];

  if (kind === 'open') {
    if (moving.size >= network.count) {
      throw new ModesError('everything is moving, so there is nothing for it to open away '
        + 'from. `open` is measured between two centroids and needs both.');
    }
    // Straight off: the line from the centroid of what stays to the centroid of
    // what moves. For a latch against a core that is the direction it has to
    // travel to uncage, and unlike `slide` it needs no axis to have been
    // measured -- a bundle has no symmetry axis to measure.
    const here = [0, 0, 0];
    const there = [0, 0, 0];
    let stayed = 0;
    for (let i = 0; i < network.count; i++) {
      const into = moving.has(i) ? here : there;
      into[0] += network.x[i]; into[1] += network.y[i]; into[2] += network.z[i];
      if (!moving.has(i)) stayed++;
    }
    for (let a = 0; a < 3; a++) { here[a] /= moving.size; there[a] /= stayed; }
    const away = [here[0] - there[0], here[1] - there[1], here[2] - there[2]];
    if (Math.hypot(away[0], away[1], away[2]) < 1e-6) {
      throw new ModesError('the moving part and the rest share a centroid, so there is no '
        + '"away" to open along. Ask for a slide or a turn about a named axis instead.');
    }
    direction = unitVector(away);
  }

  const field = new Float64Array(network.count * 3);
  for (const i of moving) {
    if (kind === 'turn') {
      // ω × (r - point), with ω along the axis: the velocity field of a turn.
      const rx = network.x[i] - point[0];
      const ry = network.y[i] - point[1];
      const rz = network.z[i] - point[2];
      field[i * 3] = direction[1] * rz - direction[2] * ry;
      field[i * 3 + 1] = direction[2] * rx - direction[0] * rz;
      field[i * 3 + 2] = direction[0] * ry - direction[1] * rx;
    } else {
      field[i * 3] = direction[0];
      field[i * 3 + 1] = direction[1];
      field[i * 3 + 2] = direction[2];
    }
  }
  return { field, moved: moving.size, kind, direction, point };
}

/**
 * The six motions that cost nothing: three translations and three turns.
 *
 * Analytic rather than discovered, because they are known exactly and because
 * the alternative is finding six eigenvalues that should be zero and are not,
 * then deciding which of the small ones were meant to be. Orthonormalised by
 * Gram-Schmidt, and a vector that collapses under it is dropped -- a collinear
 * network really does have only five.
 */
export function rigidBasis(network) {
  const n = network.count;
  const centre = [0, 0, 0];
  for (let i = 0; i < n; i++) {
    centre[0] += network.x[i]; centre[1] += network.y[i]; centre[2] += network.z[i];
  }
  centre[0] /= n; centre[1] /= n; centre[2] /= n;

  const raw = [];
  for (let axis = 0; axis < 3; axis++) {
    const translation = new Float64Array(n * 3);
    for (let i = 0; i < n; i++) translation[i * 3 + axis] = 1;
    raw.push(translation);
  }
  for (let axis = 0; axis < 3; axis++) {
    const rotation = new Float64Array(n * 3);
    const w = [0, 0, 0];
    w[axis] = 1;
    for (let i = 0; i < n; i++) {
      const rx = network.x[i] - centre[0];
      const ry = network.y[i] - centre[1];
      const rz = network.z[i] - centre[2];
      rotation[i * 3] = w[1] * rz - w[2] * ry;
      rotation[i * 3 + 1] = w[2] * rx - w[0] * rz;
      rotation[i * 3 + 2] = w[0] * ry - w[1] * rx;
    }
    raw.push(rotation);
  }

  const basis = [];
  for (const vector of raw) {
    for (const already of basis) {
      const overlap = dotOf(vector, already);
      for (let i = 0; i < vector.length; i++) vector[i] -= overlap * already[i];
    }
    const length = Math.sqrt(dotOf(vector, vector));
    if (length < 1e-8) continue;  // not an independent motion of this geometry
    for (let i = 0; i < vector.length; i++) vector[i] /= length;
    basis.push(vector);
  }
  return basis;
}

/* ----------------------------------------------------------------- the modes */

/**
 * The lowest `count` internal modes, by Lanczos on the complement of the rigid
 * motions.
 *
 * Three things make this tractable on a structure the size of a rotor.
 *
 * The Hessian is never built -- `hessianProduct` is one pass over the springs.
 *
 * The six rigid motions are *projected out* at every product rather than
 * computed and discarded. They are the true null space, and a Krylov method
 * asked for the smallest eigenvalues of a matrix with a null space spends its
 * whole budget resolving the zeros. Removing them analytically is what leaves
 * the budget for the modes somebody asked about.
 *
 * And the smallest eigenvalues of H are the largest of σI - H, which is the end
 * Lanczos converges from. σ is a Gershgorin bound, so no eigenvalue can be
 * missed by it being too small.
 *
 * What comes back is a *Krylov approximation*, and says so: each mode carries
 * the residual ‖Aq - θq‖, which is a bound on how far its eigenvalue can be
 * from the true one. Reading modes whose residual is a sizeable fraction of
 * their eigenvalue is reading noise. More `iterations` is the fix.
 */
export function lowestModes(network, count = 6, options = {}) {
  const wanted = Math.max(1, Math.min(Math.round(count), 24));
  const dimension = network.count * 3;
  const basis = rigidBasis(network);
  const internal = dimension - basis.length;
  if (wanted > internal) {
    throw new ModesError(`this network has only ${internal} internal degrees of freedom`);
  }
  // Enough to converge the modes asked for, measured rather than guessed: three
  // modes of a 480-residue rotor need about a hundred steps and six modes of
  // ubiquitin about eighty, while forty gives four of six with the rest
  // visibly unconverged. Generous rather than tight, because an unconverged
  // mode is worth less than the tenth of a second it costs to converge it --
  // and when the cap is hit anyway, `converged` says so per mode.
  const iterations = Math.max(
    8,
    Math.min(options.iterations || Math.max(100, 12 * wanted + 40), internal, MAX_ITERATIONS),
  );

  // The shift, as tight as it can safely be made. Gershgorin is a guaranteed
  // bound and a loose one -- two or three times the true largest eigenvalue on
  // the networks tried -- and every factor of looseness compresses the relative
  // gaps at the top of σI - H, which is exactly where convergence is wanted. So
  // the largest eigenvalue is estimated by power iteration and the smaller of
  // the two is used: no worse than Gershgorin, usually much better, and never
  // unsafe because the guaranteed bound is still the ceiling.
  const shift = Math.min(gershgorinBound(network), 1.15 * estimateLargest(network, basis));
  const scratch = new Float64Array(dimension);

  // A = σI - H, restricted to the complement of the rigid motions. The
  // restriction is applied on the way in as well as on the way out: an
  // arithmetic drift of the start vector back into the null space is enough to
  // put a zero mode at the top of the spectrum, where it would be reported as
  // the softest motion in the structure.
  const apply = (v, out) => {
    project(basis, v);
    hessianProduct(network, v, scratch);
    for (let i = 0; i < dimension; i++) out[i] = shift * v[i] - scratch[i];
    project(basis, out);
    return out;
  };

  // A fixed start vector, so two runs on one structure give one answer. Random
  // would be more robust against an unlucky orthogonality and less useful: a
  // mode that moves when nothing changed is indistinguishable from a bug.
  const start = new Float64Array(dimension);
  for (let i = 0; i < dimension; i++) start[i] = Math.sin((i + 1) * 0.7390851332151607);
  project(basis, start);
  const first = normalised(start);
  if (!first) throw new ModesError('the start vector collapsed into the rigid motions');

  const q = [first];
  const alpha = [];
  const beta = [];
  let previous = null;
  for (let step = 0; step < iterations; step++) {
    const w = apply(Float64Array.from(q[step]), new Float64Array(dimension));
    if (previous) {
      const b = beta[beta.length - 1];
      for (let i = 0; i < dimension; i++) w[i] -= b * previous[i];
    }
    const a = dotOf(w, q[step]);
    alpha.push(a);
    for (let i = 0; i < dimension; i++) w[i] -= a * q[step][i];

    // Full reorthogonalisation. Lanczos loses orthogonality the moment an
    // eigenvalue converges, and the symptom is the same eigenvalue returned
    // several times -- which here would be several copies of one mode reported
    // as several distinct soft motions. At these sizes the cost is nothing.
    for (let round = 0; round < 2; round++) {
      for (const earlier of q) {
        const overlap = dotOf(w, earlier);
        for (let i = 0; i < dimension; i++) w[i] -= overlap * earlier[i];
      }
    }
    project(basis, w);

    const length = Math.sqrt(dotOf(w, w));
    if (length < 1e-10) break;  // the Krylov space is exhausted; what we have is exact
    if (step + 1 >= iterations) break;
    beta.push(length);
    for (let i = 0; i < dimension; i++) w[i] /= length;
    previous = q[step];
    q.push(w);
  }

  // The tridiagonal projection, solved densely. `jacobiEigen` rather than a
  // second eigensolver in this file: it is small (one entry per Lanczos step),
  // it is already tested, and one implementation of an eigenproblem is the
  // whole argument for routing it there.
  const m = alpha.length;
  const tridiagonal = Array.from({ length: m }, () => new Array(m).fill(0));
  for (let i = 0; i < m; i++) {
    tridiagonal[i][i] = alpha[i];
    if (i + 1 < m) { tridiagonal[i][i + 1] = beta[i]; tridiagonal[i + 1][i] = beta[i]; }
  }
  const solved = jacobiEigen(tridiagonal, Math.max(200, 12 * m * m));

  const modes = [];
  for (let index = 0; index < Math.min(wanted, m); index++) {
    const theta = solved.values[index];
    const coefficients = solved.vectors[index];
    const vector = new Float64Array(dimension);
    for (let step = 0; step < m; step++) {
      const weight = coefficients[step];
      if (!weight) continue;
      const basisVector = q[step];
      for (let i = 0; i < dimension; i++) vector[i] += weight * basisVector[i];
    }
    const unit = normalised(vector) || vector;

    // The eigenvalue back in H's terms, and the residual measured rather than
    // estimated from the tridiagonal: one more product is cheap and it checks
    // the reconstruction of the eigenvector as well as the eigenvalue.
    const eigenvalue = shift - theta;
    const applied = apply(Float64Array.from(unit), new Float64Array(dimension));
    let residual = 0;
    for (let i = 0; i < dimension; i++) {
      const difference = applied[i] - theta * unit[i];
      residual += difference * difference;
    }
    residual = Math.sqrt(residual);

    modes.push({
      index: index + 1,
      eigenvalue: eigenvalue,
      // Frequency goes as the square root of the eigenvalue for equal masses.
      // A ratio between modes of one structure, not a wavenumber: γ is unset.
      frequency: Math.sqrt(Math.max(0, eigenvalue)),
      residual,
      // The residual bounds the distance from this Ritz value to a true
      // eigenvalue, so residual/eigenvalue is a bound on the relative error --
      // and that is the thing to threshold, because it is shift-independent and
      // because "this eigenvalue is good to a tenth of a per cent" is a
      // statement somebody can act on. Measured against the eigenvalue rather
      // than against the shifted one, which would make the test depend on how
      // tight the shift happened to be.
      converged: residual <= 1e-3 * Math.max(1e-12, eigenvalue),
      vector: unit,
      ...shapeOf(network, unit),
    });
  }

  return {
    modes,
    nodes: network.count,
    springs: network.pairs.count,
    cutoff: network.cutoff,
    rigid_modes: basis.length,
    internal_dof: internal,
    iterations: m,
    shift,
    unit: 'γ/Å² with γ = 1, so eigenvalues are ratios and not energies',
  };
}

/**
 * What one mode looks like: how much each residue moves, how many of them move,
 * and where it pivots.
 *
 * Collectivity is Bruschweiler's (J Chem Phys 1995): the exponential of the
 * Shannon entropy of the normalised squared displacements, over the node count.
 * One means every residue moves equally; 1/N means one residue moves and the
 * rest are still. It is the number that separates a domain motion from a loop
 * flapping, and it is the first thing to look at -- a soft mode with a
 * collectivity of 0.02 is a dangling terminus, not a mechanism.
 *
 * Hinges are the residues that stay put while their neighbours move: local
 * minima of the displacement magnitude, below a fifth of the mean. For the
 * lowest modes of a two-domain protein those are the pivot, and they are where
 * a joint goes.
 */
function shapeOf(network, vector) {
  const n = network.count;
  const magnitude = new Float64Array(n);
  let total = 0;
  for (let i = 0; i < n; i++) {
    const squared = vector[i * 3] ** 2 + vector[i * 3 + 1] ** 2 + vector[i * 3 + 2] ** 2;
    magnitude[i] = Math.sqrt(squared);
    total += squared;
  }

  let entropy = 0;
  for (let i = 0; i < n; i++) {
    const share = total > 0 ? (magnitude[i] * magnitude[i]) / total : 0;
    if (share > 0) entropy -= share * Math.log(share);
  }
  const collectivity = Math.exp(entropy) / n;

  let mean = 0;
  for (let i = 0; i < n; i++) mean += magnitude[i];
  mean /= n;
  const threshold = 0.2 * mean;

  const hinges = [];
  for (let i = 1; i < n - 1; i++) {
    if (magnitude[i] > threshold) continue;
    // A local minimum within its own chain: a chain break is not a hinge, it is
    // the end of one part and the start of another.
    if (network.chainOf[i - 1] !== network.chainOf[i]
      || network.chainOf[i + 1] !== network.chainOf[i]) continue;
    if (magnitude[i] <= magnitude[i - 1] && magnitude[i] < magnitude[i + 1]) {
      hinges.push({ residue: network.labels[i], displacement: round(magnitude[i] / mean, 4) });
    }
  }

  // Where the motion actually is, for the other half of the reading: a hinge
  // means little without knowing which parts it is between.
  const order = Array.from({ length: n }, (_, i) => i)
    .sort((a, b) => magnitude[b] - magnitude[a]);

  return {
    collectivity: round(collectivity, 4),
    hinges: hinges.slice(0, 12),
    hinge_count: hinges.length,
    moves_most: order.slice(0, 8).map((i) => ({
      residue: network.labels[i], displacement: round(magnitude[i] / mean, 4),
    })),
    per_chain: perChain(network, magnitude, mean),
  };
}

/** Mean displacement per chain, which is how a domain motion shows itself. */
function perChain(network, magnitude, mean) {
  const sums = new Map();
  for (let i = 0; i < network.count; i++) {
    const id = network.chainOf[i];
    const entry = sums.get(id) || { total: 0, count: 0 };
    entry.total += magnitude[i];
    entry.count++;
    sums.set(id, entry);
  }
  const out = {};
  for (const [id, entry] of sums) {
    out[id] = round(entry.total / entry.count / (mean || 1), 4);
  }
  return out;
}

/**
 * How much of a target motion the lowest modes can account for.
 *
 * `overlap` is the cosine between one mode and the target: the standard measure
 * of whether a model's cheapest motion is the motion that was wanted.
 * `cumulative` is the root of the summed squares over the modes so far, which is
 * the one to quote -- a target motion is rarely one mode, and "the lowest three
 * account for 0.91 of the stroke I asked for" is the statement a design is
 * judged by.
 */
export function overlapWith(modes, target) {
  const unit = normalised(target);
  if (!unit) return { overlaps: [], cumulative: 0 };
  const overlaps = [];
  let squared = 0;
  for (const mode of modes) {
    const cosine = dotOf(mode.vector, unit);
    squared += cosine * cosine;
    overlaps.push({
      mode: mode.index,
      overlap: round(Math.abs(cosine), 4),
      cumulative: round(Math.sqrt(Math.min(1, squared)), 4),
    });
  }
  return { overlaps, cumulative: round(Math.sqrt(Math.min(1, squared)), 4) };
}

/* ------------------------------------------------------------------ the maths */

/**
 * An upper bound on the largest eigenvalue, by Gershgorin.
 *
 * Needed only to be an upper bound, never to be tight: it is the shift that
 * turns "smallest eigenvalues" into "largest", and a loose one costs
 * convergence rate while a wrong one costs correctness. Each row's absolute sum
 * is accumulated exactly, over both the diagonal block (whose entries are sums
 * over the neighbours, so they are bounded by the sum of the absolute terms)
 * and the off-diagonal ones.
 */
export function gershgorinBound(network) {
  const { x, y, z, pairs, count } = network;
  const rows = new Float64Array(count * 3);
  for (let p = 0; p < pairs.count; p++) {
    const i = pairs.i[p];
    const j = pairs.j[p];
    const k = pairs.k[p];
    const rx = Math.abs(x[j] - x[i]);
    const ry = Math.abs(y[j] - y[i]);
    const rz = Math.abs(z[j] - z[i]);
    const l1 = rx + ry + rz;
    // |H_ii[a][b]| <= sum_j k |r_a r_b|, and the off-diagonal block has the
    // same magnitudes, so one pair contributes 2k|r_a| * L1(r) to row (i, a).
    const contribution = [2 * k * rx * l1, 2 * k * ry * l1, 2 * k * rz * l1];
    for (let a = 0; a < 3; a++) {
      rows[i * 3 + a] += contribution[a];
      rows[j * 3 + a] += contribution[a];
    }
  }
  let most = 0;
  for (let i = 0; i < rows.length; i++) if (rows[i] > most) most = rows[i];
  // A hair of headroom, so a shift that is exactly an eigenvalue cannot put a
  // zero at the top of the shifted spectrum.
  return most * 1.000001 + 1e-9;
}

/**
 * The largest eigenvalue, roughly, by power iteration on the internal subspace.
 *
 * Only ever used to tighten a shift, so a few per cent low is fine and is why
 * twenty-four steps is enough. It underestimates by construction -- power
 * iteration climbs towards the dominant eigenvalue from below -- which is what
 * the caller's margin is for.
 */
function estimateLargest(network, basis, steps = 24) {
  const dimension = network.count * 3;
  let v = new Float64Array(dimension);
  for (let i = 0; i < dimension; i++) v[i] = Math.sin((i + 1) * 1.1071487177940904);
  project(basis, v);
  const unit = normalised(v);
  if (!unit) return gershgorinBound(network);
  v = unit;
  let estimate = 0;
  for (let step = 0; step < steps; step++) {
    const w = hessianProduct(network, v);
    project(basis, w);
    const next = normalised(w);
    if (!next) return estimate || gershgorinBound(network);
    estimate = dotOf(v, w);  // the Rayleigh quotient, v being a unit vector
    v = next;
  }
  return estimate > 0 ? estimate : gershgorinBound(network);
}

/** Remove the rigid motions from `v`, in place. */
export function project(basis, v) {
  for (const vector of basis) {
    const overlap = dotOf(v, vector);
    if (!overlap) continue;
    for (let i = 0; i < v.length; i++) v[i] -= overlap * vector[i];
  }
  return v;
}

/**
 * The connected pieces of the spring graph, by union-find.
 *
 * Only ever asked whether there is more than one, but the members come back
 * anyway: "it is in two pieces" is not actionable and "40 residues in Q, R, S,
 * T are not touching the other 160" is.
 */
function components(count, pairI, pairJ) {
  const parent = new Int32Array(count);
  for (let i = 0; i < count; i++) parent[i] = i;
  const find = (i) => {
    let root = i;
    while (parent[root] !== root) root = parent[root];
    while (parent[i] !== root) { const next = parent[i]; parent[i] = root; i = next; }
    return root;
  };
  for (let p = 0; p < pairI.length; p++) {
    const a = find(pairI[p]);
    const b = find(pairJ[p]);
    if (a !== b) parent[a] = b;
  }
  const groups = new Map();
  for (let i = 0; i < count; i++) {
    const root = find(i);
    const members = groups.get(root) || [];
    members.push(i);
    groups.set(root, members);
  }
  return [...groups.values()].sort((a, b) => b.length - a.length);
}

function dotOf(a, b) {
  let total = 0;
  for (let i = 0; i < a.length; i++) total += a[i] * b[i];
  return total;
}

function normalised(v) {
  const length = Math.sqrt(dotOf(v, v));
  if (!(length > 1e-12)) return null;
  const out = new Float64Array(v.length);
  for (let i = 0; i < v.length; i++) out[i] = v[i] / length;
  return out;
}

function unitVector(v) {
  const length = Math.hypot(v[0] || 0, v[1] || 0, v[2] || 0);
  if (!(length > 1e-12)) return [0, 0, 1];
  return [v[0] / length, v[1] / length, v[2] / length];
}

function round(value, digits) {
  const scale = 10 ** digits;
  return Math.round(value * scale) / scale;
}
