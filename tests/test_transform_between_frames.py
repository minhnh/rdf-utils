# SPDX-License-Identifier:  MPL-2.0
import unittest
from types import SimpleNamespace

import numpy as np
from rdflib import RDF
from test_coord_selection import FRAME_A, FRAME_B, NS, _add_coord, _base_graph

from rdf_utils.constraints import ConstraintViolation
from rdf_utils.models.geom_coord import (
    PoseCoordModel,
    compose_pose_coords,
    is_sampled,
    set_coord_vectorxyz,
)
from rdf_utils.models.geom_rel import find_relation_path
from rdf_utils.models.vocab import (
    URI_DISTRIB_TYPE_SAMPLED_QUANTITY,
    URI_GEOM_PRED_W,
    URI_GEOM_PRED_X,
    URI_GEOM_PRED_Y,
    URI_GEOM_PRED_Z,
    URI_GEOM_TYPE_POSE,
)


class ComposePoseCoordsTest(unittest.TestCase):
    def setUp(self):
        self.graph = _base_graph()
        pose_coord, self.position, self.orientation = _add_coord(self.graph, "coord")
        for component in (self.position, self.orientation):
            self.graph.add((component, RDF.type, URI_DISTRIB_TYPE_SAMPLED_QUANTITY))
        self.coord = PoseCoordModel(pose_coord, self.graph)

    def test_reverse_pose_composition(self):
        for frame, translation in ((FRAME_A, (1, 2, 3)), (FRAME_B, (-1, -2, -3))):
            transform = compose_pose_coords(frame, [self.coord], self.graph)
            assert np.allclose(transform.translation, translation)

    def test_path_and_composition_through_coincident_frames(self):
        first, second = NS["c"], NS["d"]
        coincident = {FRAME_A: NS["canonical"], first: NS["canonical"], second: NS["canonical"]}
        pose = self.coord.relation.id
        for of_frame, wrt_frame, coords, translation in (
            (first, FRAME_B, [self.coord], (1, 2, 3)),
            (FRAME_B, second, [self.coord], (-1, -2, -3)),
            (first, second, [], (0, 0, 0)),
        ):
            with self.subTest(of_frame=of_frame, wrt_frame=wrt_frame):
                path = find_relation_path(
                    of_frame,
                    wrt_frame,
                    URI_GEOM_TYPE_POSE,
                    self.graph,
                    reverse=True,
                    coincident=coincident,
                )
                assert path == [pose for _ in coords]
                transform = compose_pose_coords(of_frame, coords, self.graph, coincident=coincident)
                assert np.allclose(transform.translation, translation)

        assert find_relation_path(first, FRAME_B, URI_GEOM_TYPE_POSE, self.graph) is None

    def test_coincident_representatives_must_be_canonical(self):
        first, second = NS["c"], NS["d"]
        args = (FRAME_A, FRAME_B, URI_GEOM_TYPE_POSE, self.graph)
        for coincident in ({first: second, second: FRAME_A}, {first: second, second: first}):
            with self.subTest(coincident=coincident):
                with self.assertRaisesRegex(ConstraintViolation, "directly to its representative"):
                    find_relation_path(*args, coincident=coincident)
                with self.assertRaisesRegex(ConstraintViolation, "directly to its representative"):
                    compose_pose_coords(FRAME_A, [self.coord], self.graph, coincident=coincident)

        explicit = {first: FRAME_A, FRAME_A: FRAME_A}
        assert find_relation_path(*args, coincident=explicit) == [self.coord.relation.id]

    def test_disconnected_path_rejected_before_reading_values(self):
        self.graph.remove((self.position, URI_GEOM_PRED_X, None))
        relation = SimpleNamespace(id=NS["c-in-d"], of_id=NS["c"], wrt_id=NS["d"])
        with self.assertRaisesRegex(
            ConstraintViolation, "c-in-d' is not connected to frame '.*-b'"
        ):
            compose_pose_coords(
                FRAME_A, [self.coord, SimpleNamespace(relation=relation)], self.graph
            )

    def test_sampling_status_of_pose_components(self):
        assert is_sampled(self.coord, self.graph)
        for component, predicates in (
            (self.position, (URI_GEOM_PRED_X, URI_GEOM_PRED_Y, URI_GEOM_PRED_Z)),
            (
                self.orientation,
                (URI_GEOM_PRED_X, URI_GEOM_PRED_Y, URI_GEOM_PRED_Z, URI_GEOM_PRED_W),
            ),
        ):
            for predicate in predicates:
                self.graph.remove((component, predicate, None))
            assert not is_sampled(self.coord, self.graph)
            set_coord_vectorxyz(self.coord.position_coord, (1.0, 2.0, 3.0), self.graph)


if __name__ == "__main__":
    unittest.main()
