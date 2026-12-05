from __future__ import annotations

import keyword
from collections.abc import Callable
from copy import copy
from functools import partial
from typing import TYPE_CHECKING, Any

from hare.ddl.constraints.unique_constraint import UniqueConstraint
from hare.exceptions import ConfigurationError
from hare.fields.constants import CASCADE, FOREIGN_KEY_COLUMN_SUFFIX
from hare.fields.enums import OnDelete
from hare.fields.relations.declarations import RelationProperty
from hare.fields.relations.fields.backward_foreign_key_relation import BackwardForeignKeyRelation
from hare.fields.relations.fields.declarations import BackwardOneToOneRelation
from hare.fields.relations.fields.foreign_key_field_instance import ForeignKeyFieldInstance
from hare.fields.relations.fields.many_to_many_field_instance import ManyToManyFieldInstance
from hare.fields.relations.fields.one_to_one_field_instance import OneToOneFieldInstance
from hare.fields.relations.relation_values import RelationValues
from hare.fields.relations.swappable_model_reference import SwappableModelReference
from hare.models import Model
from hare.models.class_building.model_field_collection import ModelFieldCollection
from hare.models.class_building.primary_key_declaration import PrimaryKeyDeclaration
from hare.sql.identifiers import Identifiers

if TYPE_CHECKING:
    from hare.core.apps.apps import Apps
    from hare.core.apps.declarations import ModelReference, TableIdentity
    from hare.fields.field import Field
    from hare.models.model_binding import ModelBinding


class RelationLinking:
    """The relations of the registered models linked to each other: each relation's related model found
    by name, its related_name worked out and checked, a many-to-many relation's through model and
    its foreign keys resolved, and the models a relation targets."""

    @staticmethod
    def get_related_model(apps: Apps, reference: ModelReference) -> tuple[type[Model], str]:
        """The model a relation points at - a class, its ``"app.Model"`` label or a ``swappable()``
        setting, found in the registry (a registry of its own, a migration state, holds its own class of
        the model a live class names).

        Args:
            apps: The registry.
            reference: The related model as the relation names it.

        Returns:
            The model and its name.

        Raises:
            ConfigurationError: The target doesn't exist or is abstract, or is a swapped model named directly
                instead of through ``swappable()``.
        """
        if isinstance(reference, type) and reference._declaration.abstract:
            # An abstract model has no primary key to relate to.
            raise ConfigurationError(
                f"{reference.__name__} is an abstract model (Meta.abstract = True) - it can never be "
                "the target of a relation. Point the relation at a concrete model instead."
            )
        related_model = apps.get_model(reference)
        if (
            not isinstance(reference, SwappableModelReference)
            and apps.REJECTS_SWAPPED_RELATION_TARGETS
            and (related_binding := apps.get_binding(related_model)).swapped is not None
        ):
            raise ConfigurationError(
                f"A relation points at {related_binding.full_name!r}, which has been swapped for "
                f"{related_binding.swapped!r} by the {related_binding.swappable} "
                f"setting - declare it "
                f"with swappable({related_binding.swappable!r}) instead"
            )
        if apps._preparation is not None:
            apps._preparation.include((related_model,))
        return related_model, related_model.__name__

    @staticmethod
    def get_backward_relation_name(
        related_name: str | bool | None, table_name: str, app_label: str | None, class_name: str
    ) -> str | None:
        """The name of the backward relation a relation adds to its target - the one rule the linking of
        foreign keys and many-to-many relations and makemigrations go by.

        Args:
            related_name: The relation's ``related_name``.
            table_name: The table of the model declaring the relation.
            app_label: That model's app.
            class_name: That model's class name.

        Returns:
            ``related_name`` with ``%(app_label)s``/``%(class)s`` filled in - each concrete subclass of an
            abstract base gets its own name; ``<table>s`` when it names none; None for
            ``related_name=False``, which adds no backward relation.
        """
        if related_name is False:
            return None
        if not related_name:
            return f"{table_name}s"
        name = str(related_name)
        if "%(app_label)s" not in name and "%(class)s" not in name:
            return name
        return name % {"app_label": app_label, "class": class_name.lower()}

    @staticmethod
    def init_foreign_key_or_one_to_one_field(
        apps: Apps, model: type[Model], field: str, is_one_to_one: bool = False
    ) -> None:
        """Wires a forward foreign key or one-to-one relation: its related model, the fields it points at,
        its key columns and the backward relation on the related model.

        Args:
            apps: The registry.
            model: The model declaring the relation.
            field: The relation's name.
            is_one_to_one: Whether it is a one-to-one relation.

        Raises:
            ConfigurationError: The related model or the fields pointed at are wrong.
        """
        model_binding = apps.get_binding(model)
        foreign_key_object: OneToOneFieldInstance[Any] | ForeignKeyFieldInstance[Any] = model_binding.fields_map[field]  # type: ignore[assignment]
        related_model, related_model_name = RelationLinking.get_related_model(apps, foreign_key_object.model_name)
        to_field_names, related_fields = RelationLinking.get_key_targets(
            apps, model, field, foreign_key_object, related_model, related_model_name, is_one_to_one
        )
        if related_model is model and field in to_field_names:
            # The relation's key would hold the relation itself.
            raise ConfigurationError(
                f"{model.__name__}.{field} points at {model.__name__}'s own primary key, which holds {field} - "
                "a relation of a model to itself can't be a component of its composite primary key"
            )
        source_fields, key_source_fields = RelationLinking.add_key_fields(
            model_binding, field, foreign_key_object, related_fields, to_field_names, is_one_to_one
        )
        # Keep the previous target fields until add_key_fields checks whether its columns
        # still belong to this exact graph. A changed target needs fresh conversion fields.
        foreign_key_object.to_field_instance = related_fields[0]
        foreign_key_object.to_field_names = to_field_names
        foreign_key_object.to_field_instances = tuple(related_fields)
        foreign_key_object.field_type = foreign_key_object.to_field_instance.field_type
        foreign_key_object.related_model = related_model
        foreign_key_object.source_fields = tuple(source_fields)
        foreign_key_object.db_column_names = tuple(key_source_fields)
        # The first key column is what the readers of a single-column relation read.
        foreign_key_object.source_field = source_fields[0]
        if is_one_to_one and foreign_key_object.pk:
            model_binding.primary_key_attribute = source_fields[0]
        primary_key_attribute = model_binding.primary_key_attribute
        if isinstance(primary_key_attribute, tuple) and (
            field in primary_key_attribute or any(name in primary_key_attribute for name in source_fields)
        ):
            # A composite primary key's relation component is the relation's key columns.
            component_names = tuple(
                dict.fromkeys(
                    name
                    for component in primary_key_attribute
                    for name in (source_fields if component == field else [component])
                )
            )
            model_binding.primary_key_attribute = component_names
            model_binding.pk_fields = tuple(
                model_binding.fields_map[PrimaryKeyDeclaration.get_component_name(model_binding.fields_map, name)]
                for name in component_names
            )
        foreign_key_relation = RelationLinking.get_backward_relation(
            model, foreign_key_object, source_fields, key_source_fields, is_one_to_one
        )
        RelationLinking.add_backward_relation(
            apps, model, field, foreign_key_object, related_model, related_model_name, foreign_key_relation
        )

    @staticmethod
    def get_key_targets(
        apps: Apps,
        model: type[Model],
        field: str,
        foreign_key_object: OneToOneFieldInstance[Any] | ForeignKeyFieldInstance[Any],
        related_model: type[Model],
        related_model_name: str,
        is_one_to_one: bool,
    ) -> tuple[tuple[str, ...], list[Field[Any]]]:
        """The fields of the target a relation's key references - its ``to_field``, else the target's
        primary key - each a column of its own, and the ``to_field`` set to them.

        Args:
            apps: The registry.
            model: The model of the relation.
            field: The relation's name.
            foreign_key_object: The relation.
            related_model: The target.
            related_model_name: The target's name, for the errors.
            is_one_to_one: Whether the relation is one-to-one.

        Returns:
            The referenced fields' names and the fields.

        Raises:
            ConfigurationError: The ``to_field`` names no field, or no unique one, or not the whole
                composite primary key in its order; the target's one-to-one primary key forms a
                cycle; a one-to-one primary key targets a composite key; the target's primary key
                compares WITHOUT OVERLAPS.
        """
        related_binding = apps.get_binding(related_model)
        if to_field := foreign_key_object.to_field:
            to_field_names: tuple[str, ...] = to_field if isinstance(to_field, tuple) else (to_field,)
            related_fields = []
            for name in to_field_names:
                if name not in related_binding.fields_map:
                    # May be the shadow column of the target's own not yet initialized relation.
                    RelationLinking.ensure_foreign_key_or_one_to_one_inited(apps, related_model)
                related_field = related_binding.fields_map.get(name)
                if not related_field:
                    raise ConfigurationError(f"there is no field named {name!r} in model {related_model_name!r}")
                related_fields.append(related_field)
            if len(to_field_names) == 1:
                if not related_fields[0].unique:
                    raise ConfigurationError(
                        f"field {to_field_names[0]!r} in model {related_model_name!r} is not unique"
                    )
            elif to_field_names != related_binding.primary_key_attribute_names:
                # A composite to_field must be the target's whole primary key, in its order.
                raise ConfigurationError(
                    f'{"OneToOneField" if is_one_to_one else "ForeignKeyField"} "{model.__name__}.{field}" '
                    f"to_field={to_field_names} must exactly match {related_model_name!r}'s composite "
                    f"primary key {related_binding.primary_key_attribute_names} (in the same order) - "
                    f"an "
                    "arbitrary composite UniqueConstraint target isn't supported."
                )
        elif related_binding.has_composite_primary_key:
            # A component may be the key column of the target's own relation - in place once that
            # relation is set up.
            RelationLinking.ensure_foreign_key_or_one_to_one_inited(apps, related_model)
            to_field_names = related_binding.primary_key_attribute  # type: ignore[assignment]
            related_fields = list(related_binding.pk_fields)
            foreign_key_object.to_field = to_field_names
        else:
            relation_label = "OneToOneField" if is_one_to_one else "ForeignKeyField"
            related_binding.raise_if_no_primary_key(
                f'{relation_label} "{model.__name__}.{field}" to it without to_field='
            )
            to_field_names = (related_binding.primary_key_attribute,)  # type: ignore[assignment]
            related_fields = [related_binding.pk]
            foreign_key_object.to_field = related_binding.primary_key_attribute

        if any(isinstance(related_field, OneToOneFieldInstance) for related_field in related_fields):
            # The target (typically its OneToOneField(primary_key=True)) is itself a relation with
            # no column of its own - reference the shadow column it stores its value in instead.
            RelationLinking.ensure_foreign_key_or_one_to_one_inited(apps, related_model)
            related_fields = [
                related_binding.fields_map[related_field.source_field]
                if isinstance(related_field, OneToOneFieldInstance) and related_field.source_field
                else related_field
                for related_field in related_fields
            ]
            if any(isinstance(related_field, OneToOneFieldInstance) for related_field in related_fields):
                raise ConfigurationError(
                    f'{"OneToOneField" if is_one_to_one else "ForeignKeyField"} "{model.__name__}.{field}" targets '
                    f"{related_model_name!r}, whose own OneToOneField primary key forms a cycle with it."
                )
            to_field_names = tuple(related_field.model_field_name for related_field in related_fields)
            foreign_key_object.to_field = to_field_names if len(to_field_names) > 1 else to_field_names[0]

        if is_one_to_one and foreign_key_object.pk and len(to_field_names) > 1:
            raise ConfigurationError(
                f'OneToOneField "{model.__name__}.{field}" can\'t both target a composite primary key '
                f"and be used as {model.__name__!r}'s own primary key - a composite own-PK must be "
                "declared directly via CompositePrimaryKey, not derived from a composite O2O target"
            )

        if related_binding.pk_without_overlaps and len(to_field_names) > 1:
            raise ConfigurationError(
                f'{"OneToOneField" if is_one_to_one else "ForeignKeyField"} "{model.__name__}.{field}" targets the '
                f"primary key of {related_model_name!r}, which compares its range WITHOUT OVERLAPS - a foreign "
                "key can't reference it; target a unique field of it instead"
            )

        return to_field_names, related_fields

    @staticmethod
    def add_key_fields(
        binding: ModelBinding,
        field: str,
        foreign_key_object: OneToOneFieldInstance[Any] | ForeignKeyFieldInstance[Any],
        related_fields: list[Field[Any]],
        to_field_names: tuple[str, ...],
        is_one_to_one: bool,
    ) -> tuple[list[str], list[str]]:
        """Adds the key fields of a relation - a copy of each referenced field under the relation's
        shadow name, ``<field>_id`` or ``<field>_<name>`` per component - and a composite one-to-one
        key's unique constraint.

        Args:
            binding: The model of the relation.
            field: The relation's name.
            foreign_key_object: The relation.
            related_fields: The referenced fields.
            to_field_names: Their names.
            is_one_to_one: Whether the relation is one-to-one.

        Returns:
            The key fields' names and their columns.
        """
        shadow_names = RelationLinking.get_key_field_names(field, to_field_names)

        # foreign_key_object.source_field (singular) only makes sense as a DB-column-name override for the
        # single-column case - a composite FK's per-column DB names are never customized via the
        # one source_field= kwarg on the logical field.
        key_source_field_names = (
            ((foreign_key_object.source_field or shadow_names[0]),) if len(shadow_names) == 1 else shadow_names
        )
        if foreign_key_object.index and (
            not all(related_field.indexable for related_field in related_fields)
            or binding.is_indexed_by_leading_columns(
                field, list(zip(shadow_names, key_source_field_names, strict=True))
            )
        ):
            # An index that already leads with the key column(s) serves the relation's lookups.
            foreign_key_object.index = False

        source_fields: list[str] = []
        key_source_fields: list[str] = []
        for position, (shadow_name, related_field, key_source_field) in enumerate(
            zip(shadow_names, related_fields, key_source_field_names, strict=True)
        ):
            key_foreign_key_object = copy(related_field)
            key_foreign_key_object.reference = foreign_key_object
            key_foreign_key_object.source_field = key_source_field
            # _default_is_coroutine travels with default - left as the target pk's own flag, an
            # async pk default made every FK to that model await its own (None) default on save.
            for attribute_name in (
                "index",
                "default",
                "_default_is_coroutine",
                "null",
                "generated",
                "description",
                "db_default",
                "sensitive",
            ):
                setattr(key_foreign_key_object, attribute_name, getattr(foreign_key_object, attribute_name))
            # The column holds the referenced field's value - sensitive where that field is.
            key_foreign_key_object.sensitive = foreign_key_object.sensitive or related_field.sensitive
            if len(shadow_names) > 1:
                # A composite key gets one index over all of its columns, not one per column.
                key_foreign_key_object.index = False
                # Its default is the tuple of its columns' - each column takes its own part.
                if not foreign_key_object._default_is_coroutine:
                    key_foreign_key_object.default = RelationLinking.get_component_default(
                        foreign_key_object.default, position
                    )
                    key_foreign_key_object.get_binding().static_default_is_normalized = None
            if is_one_to_one:
                key_foreign_key_object.pk = foreign_key_object.pk
                # A composite one-to-one's uniqueness is one constraint over all key columns, added
                # below.
                key_foreign_key_object.unique = foreign_key_object.unique if len(shadow_names) == 1 else False
            else:
                key_foreign_key_object.pk = False
                key_foreign_key_object.unique = False
            binding.add_field(shadow_name, key_foreign_key_object)
            source_fields.append(shadow_name)
            key_source_fields.append(key_source_field)
        binding.place_key_columns()

        if is_one_to_one and len(shadow_names) > 1:
            # The relation's own uniqueness - declared by the relation, never recorded in migration state.
            composite_unique_constraint = UniqueConstraint(fields=shadow_names)
            if composite_unique_constraint not in binding.constraints:
                binding.constraints = (*binding.constraints, composite_unique_constraint)

        return source_fields, key_source_fields

    @staticmethod
    def get_unique_relation_name(binding: ModelBinding, constraint: Any) -> str | None:
        """The composite one-to-one relation declaring the unnamed unique constraint, if any."""
        if not isinstance(constraint, UniqueConstraint) or constraint.name or constraint.condition is not None:
            return None
        fields = tuple(constraint.fields)
        return next(
            (
                name
                for name, field in binding.fields_map.items()
                if isinstance(field, OneToOneFieldInstance)
                and len(source_fields := field.source_fields) > 1
                and source_fields == fields
            ),
            None,
        )

    @staticmethod
    def get_key_field_names(field: str, to_field_names: tuple[str, ...]) -> tuple[str, ...]:
        """The names of a relation's key fields: ``<field>_id`` for one referenced field,
        ``<field>_<name>`` per referenced field for several (script -> script_id, script_version) -
        never colliding with the single one, which has no second ``_<name>`` after ``_id``.

        Args:
            field: The relation's name.
            to_field_names: The referenced fields' names.

        Returns:
            The key fields' names, in the referenced fields' order.
        """
        if len(to_field_names) == 1:
            return (f"{field}{FOREIGN_KEY_COLUMN_SUFFIX}",)
        return tuple(f"{field}_{name}" for name in to_field_names)

    @staticmethod
    def get_backward_relation(
        model: type[Model],
        foreign_key_object: OneToOneFieldInstance[Any] | ForeignKeyFieldInstance[Any],
        source_fields: list[str],
        key_source_fields: list[str],
        is_one_to_one: bool,
    ) -> BackwardForeignKeyRelation[Any]:
        """The backward relation of a relation - what the target reads the rows pointing at it by.

        Args:
            model: The model of the relation.
            foreign_key_object: The relation.
            source_fields: Its key fields' names.
            key_source_fields: Their columns.
            is_one_to_one: Whether the relation is one-to-one.

        Returns:
            The backward relation.
        """
        foreign_key_relation = (
            BackwardOneToOneRelation(
                model,
                source_fields[0],
                key_source_fields[0],
                null=True,
                description=foreign_key_object.description,
                relation_fields=tuple(source_fields),
                relation_source_fields=tuple(key_source_fields),
            )
            if is_one_to_one
            else BackwardForeignKeyRelation(
                model,
                source_fields[0],
                key_source_fields[0],
                null=foreign_key_object.null,
                description=foreign_key_object.description,
                relation_fields=tuple(source_fields),
                relation_source_fields=tuple(key_source_fields),
            )
        )
        foreign_key_relation.to_field_instance = foreign_key_object.to_field_instance
        foreign_key_relation.to_field_names = foreign_key_object.to_field_names
        foreign_key_relation.to_field_instances = foreign_key_object.to_field_instances
        return foreign_key_relation

    @staticmethod
    def add_backward_relation(
        apps: Apps,
        model: type[Model],
        field: str,
        foreign_key_object: OneToOneFieldInstance[Any] | ForeignKeyFieldInstance[Any],
        related_model: type[Model],
        related_model_name: str,
        foreign_key_relation: BackwardForeignKeyRelation[Any],
    ) -> None:
        """Adds a relation's backward relation to its target - under its ``related_name``, hidden for
        ``related_name=False``, none for a swapped model. Historical aliases sharing the
        same physical source columns reuse the existing reverse accessor.

        Args:
            apps: The registry providing table identity rules.
            model: The model of the relation.
            field: The relation's name.
            foreign_key_object: The relation.
            related_model: The target.
            related_model_name: The target's name, for the errors.
            foreign_key_relation: The backward relation.

        Raises:
            ConfigurationError: The backward relation's name is taken on the target, or reserved.
        """
        declaring_binding = apps.get_binding(model)
        if declaring_binding.swapped is not None:
            # A swapped model has no table and no rows - nothing on the target points back at it,
            # and its backward accessor would clash with the one of the model swapped in.
            return
        related_binding = apps.get_binding(related_model)
        if (backward_relation_name := foreign_key_object.related_name) is False:
            # No public accessor, but on_delete still has to reach the rows pointing back.
            related_binding.add_hidden_backward_relation(
                f"{declaring_binding.full_name}.{field}", foreign_key_relation
            )
            return
        backward_relation_name = RelationLinking.get_backward_relation_name(
            backward_relation_name, declaring_binding.db_table, declaring_binding.app, model.__name__
        )
        if foreign_key_object.related_name:
            foreign_key_object.related_name = backward_relation_name
        existing_relation = related_binding.fields_map.get(backward_relation_name)  # type: ignore[arg-type]
        if existing_relation is not None:
            if (
                isinstance(existing_relation, BackwardForeignKeyRelation)
                and type(existing_relation) is type(foreign_key_relation)
                and existing_relation.relation_fields == foreign_key_relation.relation_fields
                and existing_relation.relation_source_fields == foreign_key_relation.relation_source_fields
                and apps.get_table_identity(
                    existing_relation.related_model,
                    (existing_binding := apps.get_binding(existing_relation.related_model)).schema,
                    existing_binding.db_table,
                )
                == apps.get_table_identity(model, declaring_binding.schema, declaring_binding.db_table)
            ):
                return
            raise ConfigurationError(
                f"backward relation {backward_relation_name!r} duplicates in model {related_model_name}"
                ' - use a related_name template such as "%(app_label)s_%(class)s_..." to give each'
                " concrete model a distinct backward-accessor name."
            )
        RelationLinking.check_related_name_not_reserved(related_model, backward_relation_name, model, field)  # type: ignore[arg-type]
        related_binding.add_field(backward_relation_name, foreign_key_relation)  # type: ignore[arg-type]

    @staticmethod
    def check_related_name_not_reserved(
        related_model: type[Model], backward_relation_name: str, model: type[Model], field: str
    ) -> None:
        """Rejects a ``related_name`` that would shadow a ``Model`` attribute (``save``,
        ``filter``, ``pk``, ...) or one of ``related_model``'s own methods/attributes.

        Raises:
            ConfigurationError: ``backward_relation_name`` is taken, or is no attribute name.
        """
        if not backward_relation_name.isidentifier() or keyword.iskeyword(backward_relation_name):
            raise ConfigurationError(
                f'related_name {backward_relation_name!r} of "{model.__name__}.{field}" is no attribute name - '
                f"model {related_model.__name__} can't read the relation by it"
            )
        taken = backward_relation_name in ModelFieldCollection.get_reserved_field_names()
        if not taken:
            for base in related_model.__mro__:
                if base in Model.__mro__ or backward_relation_name not in base.__dict__:
                    continue
                attribute = base.__dict__[backward_relation_name]
                # A relation accessor generated by an earlier initialization of the same class.
                taken = not isinstance(attribute, RelationProperty)
                break
        if taken:
            raise ConfigurationError(
                f'related_name {backward_relation_name!r} of "{model.__name__}.{field}" would shadow the '
                f"{backward_relation_name!r} attribute of model {related_model.__name__} - choose another "
                "related_name."
            )

    @staticmethod
    def get_table_holders(apps: Apps) -> dict[TableIdentity, tuple[type[Model], str | None]]:
        """Who holds each table name of a registry - a model its own table, a many-to-many field the through
        table it names; looked up for every automatic through table instead of walking every model again.

        Args:
            apps: The registry.

        Returns:
            ``(connection, schema, table)`` -> ``(model, None)`` for a model's table,
            ``(model, field)`` for a through table.
        """
        table_holders: dict[TableIdentity, tuple[type[Model], str | None]] = {}
        for registered_model in apps.get_models_iterable():
            meta = apps.get_binding(registered_model)
            if meta.swapped is not None:
                # A swapped model has no table, nor through tables of its own.
                continue
            table_holders.setdefault(
                apps.get_table_identity(registered_model, meta.schema, meta.db_table), (registered_model, None)
            )
            for many_to_many_field_name in meta.many_to_many_fields:
                many_to_many_field: ManyToManyFieldInstance[Any] = meta.fields_map[many_to_many_field_name]  # type: ignore[assignment]
                if not many_to_many_field._generated and many_to_many_field.through:
                    table_holders.setdefault(
                        apps.get_table_identity(
                            many_to_many_field.through_model_class or registered_model,
                            many_to_many_field.through_schema,
                            many_to_many_field.through,
                        ),
                        (registered_model, many_to_many_field_name),
                    )
        return table_holders

    @staticmethod
    def check_auto_through_table_name_free(
        apps: Apps,
        table_holders: dict[TableIdentity, tuple[type[Model], str | None]],
        through: str,
        model: type[Model],
        field: str,
    ) -> None:
        """Rejects an auto-generated M2M through table name already used by another M2M field's
        through table or by a model's own table, then holds it for the field.

        Args:
            apps: The registry providing identifier comparison rules.
            table_holders: Who holds each table name - ``get_table_holders()``, the through tables named so far
                added.
            through: The automatic through table's name.
            model: The model declaring the field.
            field: The field's name.

        Raises:
            ConfigurationError: ``through`` is taken.
        """
        declaring_binding = apps.get_binding(model)
        key = apps.get_table_identity(model, declaring_binding.schema, through)
        holder = table_holders.get(key)
        if holder is not None and holder != (model, field):
            holder_model, holder_field_name = holder
            if holder_field_name == field and apps.get_table_identity(
                holder_model, (holder_binding := apps.get_binding(holder_model)).schema, holder_binding.db_table
            ) == apps.get_table_identity(model, declaring_binding.schema, declaring_binding.db_table):
                # The same historical field reached through another name of its source table.
                return
            if holder_field_name is None:
                raise ConfigurationError(
                    f'ManyToManyField "{model.__name__}.{field}" gets the auto-generated through table '
                    f"{through!r}, which is the table of model {holder_model.__name__} - set through= "
                    "explicitly."
                )
            raise ConfigurationError(
                f'ManyToManyField "{model.__name__}.{field}" gets the auto-generated through table '
                f'{through!r}, already used by "{holder_model.__name__}.{holder_field_name}" - set '
                "through= explicitly on one of them."
            )
        table_holders[key] = (model, field)

    @staticmethod
    def get_component_default(default: Any, position: int) -> Any:
        """The default of one key column of a relation to a composite key.

        Args:
            default: The relation's default - a tuple of the key's values, a callable giving one, or
                None.
            position: The column's place in the key.

        Returns:
            The column's part of a tuple, a callable giving its part of the callable's tuple, or None.
        """
        if callable(default):
            return partial(RelationLinking.get_called_component, default, position)
        return RelationValues.get_default_component(default, position)

    @staticmethod
    def get_called_component(default: Callable[[], Any], position: int) -> Any:
        """One column's part of the key a callable default gives.

        Args:
            default: The relation's callable default.
            position: The column's place in the key.

        Returns:
            The part - None when the callable gives None.
        """
        return RelationValues.get_default_component(default(), position)

    @staticmethod
    def ensure_foreign_key_or_one_to_one_inited(apps: Apps, target_model: type[Model]) -> None:
        """Sets up every forward relation of ``target_model`` - a ``ManyToManyField(through=...)``
        needs its through model's foreign keys resolved first.

        Args:
            apps: The registry.
            target_model: The model whose forward relations are set up.
        """
        target_binding = apps.get_binding(target_model)
        if target_binding._foreign_key_or_one_to_one_inited:
            return
        target_binding._foreign_key_or_one_to_one_inited = True
        # A OneToOneField primary key goes first: a relation pointing back at this model while
        # its fields are still being initialized needs its primary key column already in place.
        one_to_one_fields = sorted(target_binding.one_to_one_fields)
        primary_key_one_to_one_fields = [field for field in one_to_one_fields if target_binding.fields_map[field].pk]
        for field in primary_key_one_to_one_fields:
            RelationLinking.init_foreign_key_or_one_to_one_field(apps, target_model, field, is_one_to_one=True)
        primary_key_relations = {
            PrimaryKeyDeclaration.get_component_name(target_binding.fields_map, component)
            for component in target_binding.primary_key_attribute_names
        }
        relation_fields = [
            *((field, False) for field in sorted(target_binding.foreign_key_fields)),
            *((field, True) for field in one_to_one_fields if field not in primary_key_one_to_one_fields),
        ]
        for field, is_one_to_one in sorted(
            relation_fields,
            key=lambda relation: relation[0] not in primary_key_relations,
        ):
            RelationLinking.init_foreign_key_or_one_to_one_field(
                apps, target_model, field, is_one_to_one=is_one_to_one
            )

    @staticmethod
    def find_many_to_many_through_foreign_key(
        apps: Apps, through_model: type[Model], target_model: type[Model], side_label: str
    ) -> ForeignKeyFieldInstance[Any]:
        """The one ``ForeignKeyField`` of ``through_model`` pointing at ``target_model``, matched by
        physical table - historical names of a moved model can coexist in a migration state.

        Raises:
            ConfigurationError: There is no such field, or there are several.
        """
        target_binding = apps.get_binding(target_model)
        target_key = apps.get_table_identity(target_model, target_binding.schema, target_binding.db_table)
        through_binding = apps.get_binding(through_model)
        candidates = [
            name
            for name in through_binding.foreign_key_fields
            if (related := through_binding.fields_map[name].related_model) is not None  # type: ignore[attr-defined]
            and apps.get_table_identity(
                related, (related_binding := apps.get_binding(related)).schema, related_binding.db_table
            )
            == target_key
        ]
        if len(candidates) != 1:
            raise ConfigurationError(
                f"ManyToManyField through model {through_model.__name__!r} must have exactly one "
                f"ForeignKeyField pointing to {target_model.__name__!r} for its {side_label} side, "
                f"found {len(candidates)}."
            )
        through_foreign_key: ForeignKeyFieldInstance[Any] = through_binding.fields_map[candidates[0]]  # type: ignore[assignment]
        # Every M2M read/write keys a through row by the target's primary key - a to_field= on any
        # other column would store values no M2M operation can match.
        if through_foreign_key.to_field_names != target_binding.primary_key_attribute_names:
            raise ConfigurationError(
                f"ManyToManyField through model {through_model.__name__!r} field {candidates[0]!r} must "
                f"reference {target_model.__name__!r}'s primary key "
                f"{target_binding.primary_key_attribute_names}, not "
                f"to_field={through_foreign_key.to_field!r}."
            )
        return through_foreign_key

    @staticmethod
    def reconcile_many_to_many_through_on_delete(
        intended_on_delete: OnDelete,
        foreign_key_field: ForeignKeyFieldInstance[Any],
        many_to_many_field_name: str,
        side_label: str,
    ) -> OnDelete:
        """Reconciles a ``ManyToManyField(through=Model)``'s ``on_delete`` with the through model's
        foreign key to one side - the key is what the delete cascade and the DDL act on. A side left
        at the default ``CASCADE`` takes the other's; two different declared values raise.

        Raises:
            ConfigurationError: Both sides declare different values, or the value doesn't fit the
                foreign key (``SET_NULL`` needs ``null=True``, ``SET_DEFAULT`` a ``db_default`` - or
                a ``default`` with ``db_constraint=False``).
        """
        foreign_key_on_delete = foreign_key_field.on_delete
        if intended_on_delete in (foreign_key_on_delete, CASCADE):
            return foreign_key_on_delete
        if foreign_key_on_delete != CASCADE:
            raise ConfigurationError(
                f"ManyToManyField {many_to_many_field_name!r} declares on_delete={intended_on_delete.name}, but "
                f"its through model's own FK field pointing at the {side_label} side already declares "
                f"on_delete={foreign_key_on_delete.name} - set on_delete only once, on the through model's FK field."
            )
        if intended_on_delete == OnDelete.SET_NULL and not foreign_key_field.null:
            raise ConfigurationError(
                f"ManyToManyField {many_to_many_field_name!r} declares on_delete=SET_NULL, but its through "
                f"model's own FK field pointing at the {side_label} side isn't null=True - add "
                "null=True to that field."
            )
        if intended_on_delete == OnDelete.SET_DEFAULT:
            # The FK field's own constructor never saw SET_DEFAULT (it was left at CASCADE), so
            # the requirement it would have enforced there is checked here instead.
            requirement_error = foreign_key_field.get_set_default_requirement_error()
            if requirement_error is not None:
                raise ConfigurationError(
                    f"ManyToManyField {many_to_many_field_name!r} declares on_delete=SET_DEFAULT, but its through "
                    f"model's own FK field pointing at the {side_label} side doesn't qualify: "
                    f"{requirement_error}."
                )
        foreign_key_field.on_delete = intended_on_delete
        return intended_on_delete

    @staticmethod
    def expand_many_to_many_key(explicit_key: str, base_name: str, pk_names: tuple[str, ...]) -> tuple[str, ...]:
        """The through-table column names of one side of a ``ManyToManyField``: one column for a
        single-column key, one ``<prefix>_<pk_name>`` column per part of a composite key.
        """
        if len(pk_names) == 1:
            return (explicit_key or Identifiers.get_within_limit(f"{base_name}{FOREIGN_KEY_COLUMN_SUFFIX}"),)
        prefix = explicit_key or base_name
        return tuple(Identifiers.get_within_limit(f"{prefix}_{name}") for name in pk_names)
