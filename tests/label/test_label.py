from django.test import TestCase

from endoreg_db.models.label import Label, LabelSet, LabelType


class LabelModelTest(TestCase):
    label_type: LabelType
    outside_label: Label
    low_quality_label: Label

    @classmethod
    def setUpTestData(cls):
        cls.label_type = LabelType.objects.create(name="classification")
        cls.outside_label = Label.objects.create(
            name="outside",
            label_type=cls.label_type,
        )
        cls.low_quality_label = Label.objects.create(
            name="low_quality",
            label_type=cls.label_type,
        )

    def test_label_outside_exists(self) -> None:
        self.assertEqual(Label.get_outside_label(), self.outside_label)

    def test_label_low_quality_exists(self) -> None:
        self.assertEqual(Label.get_low_quality_label(), self.low_quality_label)

    def test_label_set_preserves_membership_and_returns_labels_by_name(self) -> None:
        label_set = LabelSet.objects.create(name="classification", version=1)
        label_set.labels.set([self.outside_label, self.low_quality_label])

        labels = label_set.get_labels_in_order()

        self.assertEqual(labels, [self.low_quality_label, self.outside_label])
        for label in labels:
            self.assertEqual(label.label_type, self.label_type)
