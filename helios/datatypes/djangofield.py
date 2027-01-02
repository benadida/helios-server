"""
taken from

http://www.djangosnippets.org/snippets/377/

and adapted to LDObject
"""

from django.db import models
from django.db.models.query_utils import DeferredAttribute

from helios import utils
from . import BaseArrayOfObjects, LDObject, get_class


class _RawLDJSON(object):
    """
    Marker holding a raw JSON string loaded from the database until the field
    is first read on a model instance, when the row's datatype is available.
    """
    __slots__ = ('raw_json',)

    def __init__(self, raw_json):
        self.raw_json = raw_json


class LazyLDObjectDescriptor(DeferredAttribute):
    """
    Data descriptor for crypto LDObjectFields that resolve their serializer type
    from the model instance's datatype on first read.

    Subclasses DeferredAttribute so QuerySet.defer()/only() keeps working, and
    defines both __get__ and __set__ so Django's Model.__init__ stores loaded
    markers through the descriptor instead of shadowing it.
    """

    def __get__(self, instance, cls=None):
        if instance is None:
            return self
        val = super(LazyLDObjectDescriptor, self).__get__(instance, cls)
        if isinstance(val, _RawLDJSON):
            resolved = self.field.deserialize_for_instance(instance, val.raw_json)
            instance.__dict__[self.field.attname] = resolved
            return resolved
        return val

    def __set__(self, instance, value):
        instance.__dict__[self.field.attname] = value


def _resolve_field_type(instance, field_name):
    """
    Look up the LDObject type for `field_name` from `instance.datatype`'s family.
    """
    ld_cls = get_class(instance.datatype)
    if field_name in ld_cls.STRUCTURED_FIELDS:
        return ld_cls.STRUCTURED_FIELDS[field_name]
    stored = getattr(ld_cls, 'STORED_FIELDS', None)
    if stored and field_name in stored:
        return stored[field_name]
    raise ValueError("No field type registered for %s on %s" % (field_name, instance.datatype))


def _expected_curve(field_type):
    """
    Return the curve name expected by `field_type` (e.g. 'P-384', 'P-521'), or None for legacy.
    """
    t = field_type
    while isinstance(t, type) and issubclass(t, BaseArrayOfObjects):
        t = t.ELEMENT_TYPE
    if isinstance(t, str):
        cls = get_class(t)
    else:
        cls = t
    return getattr(cls, 'CURVE_NAME', None)


def _validate_value_scheme(value, field_type):
    """
    Verify that `value`'s own scheme/datatype (if it carries one) agrees with `field_type`,
    recursing into nested lists (e.g. decryption_factors, decryption_proofs).
    """
    if isinstance(field_type, type) and issubclass(field_type, BaseArrayOfObjects):
        if not isinstance(value, list):
            raise ValueError("Expected list for %r, got %r" % (field_type, type(value).__name__))
        for el in value:
            if el is not None:
                _validate_value_scheme(el, field_type.ELEMENT_TYPE)
        return

    if hasattr(value, 'datatype') and isinstance(field_type, str):
        if value.datatype != field_type:
            raise ValueError(
                "Object datatype %r does not match field type %r" % (value.datatype, field_type)
            )

    expected_curve = _expected_curve(field_type)
    obj_curve = getattr(value, 'curve', None)
    if expected_curve is not None:
        if obj_curve is not None and obj_curve != expected_curve:
            raise ValueError(
                "Object curve %r does not match expected curve %r" % (obj_curve, expected_curve)
            )
        # Reject legacy integer-group objects on a curve field
        if obj_curve is None and not hasattr(value, 'datatype'):
            raise ValueError(
                "Expected %s object for %r, got %r" % (expected_curve, field_type, type(value).__name__)
            )
    else:
        if obj_curve is not None:
            raise ValueError(
                "Curve object (%s) cannot be stored in legacy field %r" % (obj_curve, field_type)
            )
        if field_type == 'core/BigInteger' and (not isinstance(value, int) or isinstance(value, bool)):
            raise ValueError(
                "Expected integer for core/BigInteger, got %r" % (type(value).__name__,)
            )


def _infer_type_without_instance(value, field_name):
    """
    For row-less ORM paths (QuerySet.update, filter, bulk_update), determine the
    datatype from `value` itself if it carries its own scheme. Raises ValueError
    otherwise.
    """
    if hasattr(value, 'datatype'):
        return value.datatype

    curve = getattr(value, 'curve', None)
    if curve is not None:
        from helios.crypto import ec as crypto_ec
        prefix = crypto_ec.get_curve(curve).datatype_prefix
        if isinstance(value, crypto_ec.ECPublicKey):
            return '%s/EGPublicKey' % prefix
        if isinstance(value, crypto_ec.ECSecretKey):
            return '%s/EGSecretKey' % prefix
        if isinstance(value, crypto_ec.ECDLogProof):
            return '%s/DLogProof' % prefix
        if isinstance(value, crypto_ec.ECZKProof):
            return '%s/EGZKProof' % prefix
        if isinstance(value, crypto_ec.ECCiphertext):
            return '%s/EGCiphertext' % prefix

    from helios.crypto import algs, elgamal
    if isinstance(value, (elgamal.PublicKey, algs.EGPublicKey)):
        return 'legacy/EGPublicKey'
    if isinstance(value, (elgamal.SecretKey, algs.EGSecretKey)):
        return 'legacy/EGSecretKey'
    if isinstance(value, (elgamal.DLogProof, algs.DLogProof)):
        return 'legacy/DLogProof'
    if isinstance(value, (elgamal.ZKProof, algs.EGZKProof)):
        return 'legacy/EGZKProof'
    if isinstance(value, (elgamal.Ciphertext, algs.EGCiphertext)):
        return 'legacy/EGCiphertext'

    raise ValueError(
        "Cannot serialize %r for dynamic LDObjectField '%s' without a model instance"
        % (type(value).__name__, field_name)
    )


class LDObjectField(models.TextField):
    """
    LDObject is a generic textfield that neatly serializes/unserializes
    JSON objects seamlessly.

    deserialization_params added on 2011-01-09 to provide additional hints at deserialization time.
    dynamic_type=True defers deserialization until first read on the model instance, resolving
    the serializer type from the row's datatype family.
    """

    def __init__(self, type_hint=None, dynamic_type=False, **kwargs):
        self.type_hint = type_hint
        self.dynamic_type = dynamic_type
        super(LDObjectField, self).__init__(**kwargs)

    @property
    def descriptor_class(self):
        if self.dynamic_type:
            return LazyLDObjectDescriptor
        return DeferredAttribute

    def deserialize_for_instance(self, instance, raw_json):
        parsed_value = utils.from_json(raw_json)
        if parsed_value is None:
            return None
        field_type = _resolve_field_type(instance, self.name)
        return LDObject.fromDict(parsed_value, type_hint=field_type).wrapped_obj

    def to_python(self, value):
        """Convert our string value to LDObject after we load it from the DB"""
        if not isinstance(value, str):
            return value

        if self.dynamic_type:
            if value == "":
                return None
            # Keep raw JSON string for fixture loading (save_base(raw=True)) and
            # direct string values; DB loads go through from_db_value -> _RawLDJSON.
            return value

        return self.from_db_value(value)

    # noinspection PyUnusedLocal
    def from_db_value(self, value, *args, **kwargs):
        if value is None or value == "":
            return None

        if self.dynamic_type:
            if isinstance(value, str):
                return _RawLDJSON(value)
            return value

        # in some cases, we're loading an existing array or dict,
        # from_json takes care of this duality
        parsed_value = utils.from_json(value)
        if parsed_value is None:
            return None

        # we give the wrapped object back because we're not dealing with serialization types
        return_val = LDObject.fromDict(parsed_value, type_hint=self.type_hint).wrapped_obj
        return return_val

    def pre_save(self, model_instance, add):
        if not self.dynamic_type:
            return super(LDObjectField, self).pre_save(model_instance, add)

        if self.attname in model_instance.__dict__:
            value = model_instance.__dict__[self.attname]
        else:
            value = getattr(model_instance, self.attname)

        if isinstance(value, _RawLDJSON):
            return value.raw_json

        if value is None or isinstance(value, str):
            return value

        field_type = _resolve_field_type(model_instance, self.name)
        _validate_value_scheme(value, field_type)
        ld_object = LDObject.instantiate(value, datatype=field_type)
        return ld_object.serialize()

    def get_prep_value(self, value):
        """Convert our JSON object to a string before we save"""
        if isinstance(value, _RawLDJSON):
            return value.raw_json

        if isinstance(value, str):
            return value

        if value is None:
            return None

        if self.dynamic_type:
            datatype = _infer_type_without_instance(value, self.name)
            ld_object = LDObject.instantiate(value, datatype=datatype)
            return ld_object.serialize()

        # instantiate the proper LDObject to dump it appropriately
        ld_object = LDObject.instantiate(value, datatype=self.type_hint)
        return ld_object.serialize()

    def value_to_string(self, obj):
        if self.dynamic_type:
            if self.attname in obj.__dict__:
                val = obj.__dict__[self.attname]
                if isinstance(val, _RawLDJSON):
                    return val.raw_json
            return self.pre_save(obj, add=False)

        value = self.value_from_object(obj)
        return self.get_db_prep_value(value, None)
