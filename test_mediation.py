"""Mediation checklist trigger and Zapier-style sequence copy."""

import unittest

from config import (
    MEDIATION,
    MEDIATION_ANA_DEFAULT,
    is_docketflow_mediation_event,
    mediation_roles_from_topic,
)


DOCKETFLOW_MEDIATION = (
    "*DocketFlow* — <mailto:valeria@ramosjames.com|valeria@ramosjames.com> "
    "created events\n"
    "Eduardo Garcia Camacho (964)\n"
    'Added "Mediation - EH" (2026-12-15)\n'
    "<https://rjl-docket-flow.vercel.app/cases/abc|Open in DocketFlow>"
)

DOCKETFLOW_CALLBACK = (
    "*DocketFlow* — <mailto:stephany@ramosjames.com|stephany@ramosjames.com> "
    "created events\n"
    "Eduardo Garcia Camacho (964)\n"
    'Added "Callback Request - AC" (2026-11-24)\n'
    "<https://rjl-docket-flow.vercel.app/cases/abc|Open in DocketFlow>"
)


def _render(template: str, **roles) -> str:
    return template.format(
        paralegal=f"<@{roles['paralegal']}>",
        attorney=f"<@{roles['attorney']}>",
        ana=f"<@{roles['ana']}>",
        checklist=roles.get("checklist", ""),
    )


class DocketFlowTriggerTests(unittest.TestCase):
    def test_mediation_added_fires(self):
        self.assertTrue(is_docketflow_mediation_event(DOCKETFLOW_MEDIATION))

    def test_other_calendar_events_do_not_fire(self):
        self.assertFalse(is_docketflow_mediation_event(DOCKETFLOW_CALLBACK))
        self.assertFalse(is_docketflow_mediation_event(
            '*DocketFlow* created events\nAdded "Trial - EH" (2027-12-13)'))
        self.assertFalse(is_docketflow_mediation_event("mediation checklist"))
        self.assertFalse(is_docketflow_mediation_event(""))

    def test_mediation_title_variants(self):
        for title in (
            "Mediation",
            "Client Mediation",
            "Mediation Prep Call",
            "mediation conference",
        ):
            text = f'*DocketFlow* created events\nAdded "{title}" (2026-12-01)'
            self.assertTrue(is_docketflow_mediation_event(text), title)


class MediationCopyTests(unittest.TestCase):
    def test_followups_are_day_1_3_and_14(self):
        delays = [delay for delay, _text in MEDIATION.followups]
        self.assertEqual(delays, [86400, 3 * 86400, 14 * 86400])

    def test_initial_message_tags_paralegal_and_attorney(self):
        roles = {"paralegal": "U_PARA", "attorney": "U_ATT", "ana": "U_ANA"}
        checklist = "\n".join(_render(item, **roles) for item in MEDIATION.checklist)
        text = _render(MEDIATION.initial, checklist=checklist, **roles)
        self.assertIn("<@U_PARA>", text)
        self.assertIn("<@U_ATT>", text)
        self.assertIn("<@U_ANA>", text)
        self.assertIn("Calendar client mediation prep", text)
        self.assertIn("Send mediation invoice to <@U_ANA>", text)
        self.assertIn("for visibility", text)

    def test_day_followups_match_zapier_intent(self):
        roles = {"paralegal": "U_PARA", "attorney": "U_ATT", "ana": "U_ANA"}
        day1, day3, day14 = [
            _render(template, **roles) for _delay, template in MEDIATION.followups
        ]
        self.assertIn("<@U_PARA>", day1)
        self.assertIn("tasks 1–3", day1)
        self.assertIn("<@U_PARA>", day3)
        self.assertIn("invoice", day3.lower())
        self.assertIn("<@U_ANA>", day3)
        self.assertIn("<@U_PARA>", day14)
        self.assertIn("<@U_ANA>", day14)
        self.assertIn("mediator payment", day14.lower())


class MediationRoleTests(unittest.TestCase):
    def test_topic_labels_pick_paralegal_owner(self):
        roles = mediation_roles_from_topic(
            "Attorney <@UATT> | Paralegal <@UPARA> | LA <@ULA>",
            bot_id="UBOT",
        )
        self.assertEqual(roles["attorney"], "UATT")
        self.assertEqual(roles["paralegal"], "UPARA")
        self.assertEqual(roles["ana"], MEDIATION_ANA_DEFAULT)

    def test_ordered_topic_mentions_when_labels_missing(self):
        roles = mediation_roles_from_topic("<@U1> <@U2> <@U3>", bot_id="UBOT")
        self.assertEqual(roles["attorney"], "U1")
        self.assertEqual(roles["paralegal"], "U2")

    def test_message_mentions_fill_gaps(self):
        roles = mediation_roles_from_topic(
            "",
            raw_text="please start <@UPARA> <@UATT>",
            bot_id="UBOT",
            ana_id="UANA",
        )
        self.assertEqual(roles["paralegal"], "UPARA")
        self.assertEqual(roles["attorney"], "UATT")
        self.assertEqual(roles["ana"], "UANA")


if __name__ == "__main__":
    unittest.main()
