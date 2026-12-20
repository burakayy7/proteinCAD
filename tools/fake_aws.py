"""Stand-ins for the AWS services proteinCAD uses.

    from fake_aws import FakeDynamo, FakeS3, FakeSqs, FakeEc2

Each one answers the handful of calls the code actually makes, in the shapes
boto3 uses, and records what it was asked for. Anything unimplemented raises
rather than returning a plausible empty answer -- a silent None here would show
up as a mysterious failure three assertions later.

They are in their own file because two things need them: tools/check_cloud.py,
which asserts against them, and the browser stub that puts the real Lambda code
behind an HTTP port so the hosted path can be driven on a laptop.

Deliberately not general. A parser that accepted more than the code writes
would stop being a check on what the code writes.
"""

from __future__ import annotations

import base64
import json
import os
import re

from proteincad import cloud_api


class Refused(Exception):
    """What DynamoDB raises when a ConditionExpression does not hold."""

    def __init__(self):
        super().__init__("The conditional request failed")
        self.response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class Boom(Exception):
    """An AWS call that fails for some reason of its own."""


def _plain(attribute):
    return cloud_api._plain(attribute)


def _value(item, name):
    return _plain(item[name]) if name in item else None


class FakeDynamo:
    """A table with a primary key of (pk, sk) and one index, by_user.

    Understands the two update forms this codebase uses -- `SET a = :v` with
    escaped names, and `ADD counter :n` -- and the conditions written against
    them. Deliberately not a general implementation: a parser that accepted
    more than the code writes would stop being a check on what the code writes.
    """

    def __init__(self):
        self.items: dict = {}
        self.calls: list = []

    # -- helpers ----------------------------------------------------------

    @staticmethod
    def _key(key):
        return (_plain(key["pk"]), _plain(key["sk"]))

    def _resolve(self, name, names):
        return names.get(name, name) if names else name

    def _condition(self, text, item, values, names):
        """Evaluate the small grammar the code uses: comparisons and existence
        tests joined by AND / OR, left to right, no parentheses."""
        tokens = re.split(r"\s+(AND|OR)\s+", text.strip())
        result = self._term(tokens[0], item, values, names)
        index = 1
        while index < len(tokens) - 1:
            joiner, term = tokens[index], tokens[index + 1]
            value = self._term(term, item, values, names)
            result = (result and value) if joiner == "AND" else (result or value)
            index += 2
        return result

    def _term(self, text, item, values, names):
        text = text.strip()
        exists = re.match(r"attribute_(not_)?exists\(([^)]+)\)", text)
        if exists:
            name = self._resolve(exists.group(2).strip(), names)
            present = name in item
            return (not present) if exists.group(1) else present
        compare = re.match(r"(\S+)\s*(<=|>=|<>|=|<|>)\s*(:\w+)", text)
        if not compare:
            raise AssertionError(f"the stand-in cannot read the condition {text!r}")
        name = self._resolve(compare.group(1), names)
        if name not in item:
            return False
        left = _plain(item[name])
        right = _plain(values[compare.group(3)])
        op = compare.group(2)
        if op == "=":
            return left == right
        if op == "<>":
            return left != right
        if op == "<":
            return left < right
        if op == "<=":
            return left <= right
        if op == ">":
            return left > right
        return left >= right

    # -- the api ----------------------------------------------------------

    def put_item(self, TableName, Item, **_):
        self.calls.append(("put_item", TableName))
        self.items[self._key(Item)] = dict(Item)

    def get_item(self, TableName, Key, **_):
        self.calls.append(("get_item", TableName))
        item = self.items.get(self._key(Key))
        return {"Item": dict(item)} if item else {}

    def delete_item(self, TableName, Key, **_):
        self.calls.append(("delete_item", TableName))
        self.items.pop(self._key(Key), None)

    def update_item(self, TableName, Key, UpdateExpression,
                    ExpressionAttributeValues=None, ExpressionAttributeNames=None,
                    ConditionExpression=None, **_):
        self.calls.append(("update_item", TableName))
        where = self._key(Key)
        item = dict(self.items.get(where) or {})
        if not item:
            item = dict(Key)

        values = ExpressionAttributeValues or {}
        names = ExpressionAttributeNames or {}

        if ConditionExpression and not self._condition(ConditionExpression, item, values, names):
            raise Refused()

        for clause, body in self._clauses(UpdateExpression):
            if clause == "SET":
                for assignment in self._split(body):
                    left, right = assignment.split("=", 1)
                    name = self._resolve(left.strip(), names)
                    right = right.strip()
                    keep = re.match(r"if_not_exists\(([^,]+),\s*(:\w+)\)", right)
                    if keep:
                        if name in item:
                            continue
                        item[name] = values[keep.group(2)]
                    else:
                        item[name] = values[right]
            elif clause == "ADD":
                for addition in self._split(body):
                    left, right = addition.split()
                    name = self._resolve(left.strip(), names)
                    current = _plain(item[name]) if name in item else 0
                    item[name] = {"N": str(current + _plain(values[right.strip()]))}
            else:
                raise AssertionError(f"the stand-in cannot read {clause}")

        self.items[where] = item
        if _.get("ReturnValues") == "ALL_NEW":
            return {"Attributes": dict(item)}
        return {}

    @staticmethod
    def _clauses(expression):
        parts = re.split(r"\b(SET|ADD|REMOVE|DELETE)\b", expression)
        out = []
        for index in range(1, len(parts) - 1, 2):
            out.append((parts[index], parts[index + 1]))
        return out

    @staticmethod
    def _split(body):
        """Top-level commas only -- if_not_exists(expires, :ttl) is one piece."""
        pieces, depth, current = [], 0, ""
        for character in body:
            if character == "(":
                depth += 1
            elif character == ")":
                depth -= 1
            if character == "," and depth == 0:
                pieces.append(current)
                current = ""
            else:
                current += character
        pieces.append(current)
        return [piece.strip() for piece in pieces if piece.strip()]

    def query(self, TableName, KeyConditionExpression, ExpressionAttributeValues,
              IndexName=None, ScanIndexForward=True, Limit=40, **_):
        """Two shapes, because the code makes two kinds of query.

        `by_user` for somebody's job list, sorted by when it was made, and the
        base table by partition key for everything under pk=MACHINE. Anything
        else raises rather than guessing.
        """
        self.calls.append(("query", IndexName or "base"))
        wanted = _plain(list(ExpressionAttributeValues.values())[0])

        if IndexName == "by_user":
            found = [item for item in self.items.values()
                     if _value(item, "user_id") == wanted]
            found.sort(key=lambda item: _value(item, "created") or 0,
                       reverse=not ScanIndexForward)
        elif IndexName is None and KeyConditionExpression.strip().startswith("pk ="):
            found = [item for key, item in self.items.items() if key[0] == wanted]
            found.sort(key=lambda item: _value(item, "sk") or "")
        else:
            raise AssertionError(
                f"the stand-in cannot read the query {KeyConditionExpression!r} "
                f"on {IndexName!r}")
        return {"Items": [dict(item) for item in found[:Limit]]}


# What each Lambda may do to the bucket, mirroring the IAM in
# deploy/aws/cdk/proteincad_stack.py. Enforced below, and held against the
# rendered policy by tools/check_stack.py, so the two cannot drift.
#
# Worth enforcing because the stand-ins otherwise have no permissions at all:
# every route works here no matter what its role is allowed, and an IAM gap is
# invisible until somebody presses the button in production. The submit
# function writing a spec it could not read back was exactly that -- the fold
# route is covered by a check that passed throughout.
LAMBDA_S3 = {
    "submit": {"get": ("specs/", "results/"), "put": ("specs/",), "delete": ()},
    # accounts/ is what people keep with their account. The api function signs
    # the browser's uploads, so the permission to put there is its own, and it
    # lists and deletes there when a campaign is read or removed.
    "api": {"get": ("results/", "accounts/"), "put": ("accounts/",),
            "delete": ("accounts/",)},
}


class Denied(Exception):
    """What S3 says when the caller's role does not allow the action."""

    def __init__(self, action, key, function):
        super().__init__(
            f"AccessDenied: the {function} function is not authorized to perform "
            f"{action} on {key} -- see LAMBDA_S3 in tools/fake_aws.py and the "
            f"grants in deploy/aws/cdk/proteincad_stack.py")
        self.response = {"Error": {"Code": "AccessDenied"}}


# Which functions may use the key that seals an account's API keys. Mirrored in
# the rendered policy by tools/check_stack.py, for the same reason as LAMBDA_S3:
# the stand-ins have no permissions of their own, so without this a worker
# reading somebody's key would work here and be refused only in production.
LAMBDA_KMS = {"api": ("encrypt", "decrypt")}


class FakeKms:
    """Seals a value so that it can only be opened by whoever asks as it was.

    Not encryption. The point is the contract the code relies on, in a form
    small enough to read: a value comes back only with the same key id and the
    same encryption context, the stored form does not contain the plaintext,
    and a role that was not granted the action is refused.
    """

    def __init__(self):
        self.calls: list = []

    @staticmethod
    def _tag(KeyId, EncryptionContext):
        return json.dumps([KeyId, sorted((EncryptionContext or {}).items())]).encode()

    def _allowed(self, action):
        function = os.environ.get("PROTEINCAD_FUNCTION", "")
        if not function:                        # the worker, or a direct test
            return
        if action not in LAMBDA_KMS.get(function, ()):
            raise Denied(f"kms:{action.title()}", "the account key", function)

    def encrypt(self, KeyId, Plaintext, EncryptionContext=None, **_):
        self._allowed("encrypt")
        self.calls.append(("encrypt", KeyId, dict(EncryptionContext or {})))
        tag = self._tag(KeyId, EncryptionContext)
        scrambled = bytes(byte ^ 0x5A for byte in Plaintext)
        return {"CiphertextBlob": len(tag).to_bytes(2, "big") + tag + scrambled}

    def decrypt(self, CiphertextBlob, KeyId=None, EncryptionContext=None, **_):
        self._allowed("decrypt")
        self.calls.append(("decrypt", KeyId, dict(EncryptionContext or {})))
        size = int.from_bytes(CiphertextBlob[:2], "big")
        tag, scrambled = CiphertextBlob[2:2 + size], CiphertextBlob[2 + size:]
        if tag != self._tag(KeyId, EncryptionContext):
            error = Boom("InvalidCiphertextException")
            error.response = {"Error": {"Code": "InvalidCiphertextException"}}
            raise error
        return {"Plaintext": bytes(byte ^ 0x5A for byte in scrambled)}


class FakeS3:
    # Small, so that a listing of a campaign with a few files crosses a page and
    # the code that follows `NextContinuationToken` is actually exercised.
    page_size = 1000

    def __init__(self):
        self.objects: dict = {}
        self.signed: list = []

    def _allowed(self, action, key):
        """Refuse what the running function's role would refuse."""
        rules = LAMBDA_S3.get(os.environ.get("PROTEINCAD_FUNCTION", ""))
        if rules is None:                       # the worker, or a direct test
            return
        if not key.startswith(tuple(rules.get(action, ())) or ("\0",)):
            raise Denied(f"s3:{action.title()}Object", key,
                         os.environ.get("PROTEINCAD_FUNCTION"))

    def put_object(self, Bucket, Key, Body, **_):
        self._allowed("put", Key)
        self.objects[(Bucket, Key)] = Body if isinstance(Body, bytes) else str(Body).encode()

    def get_object(self, Bucket, Key, **_):
        self._allowed("get", Key)
        if (Bucket, Key) not in self.objects:
            raise Boom(f"NoSuchKey: {Key}")
        return {"Body": self.objects[(Bucket, Key)]}

    def generate_presigned_url(self, operation, Params, ExpiresIn, **_):
        self.signed.append((operation, Params["Key"], ExpiresIn))
        return f"https://bucket.example/{Params['Key']}?X-Amz-Expires={ExpiresIn}"

    # -- what the account routes use ----------------------------------------

    def generate_presigned_post(self, Bucket, Key, Conditions=None, ExpiresIn=3600,
                                Fields=None, **_):
        """The form a browser posts an object with, and the limit it carries.

        Refused here if the signing role could not put the key, because on AWS
        the upload runs with the signer's permissions and fails later, in the
        browser, with a 403 that does not say whose grant was missing.
        """
        self._allowed("put", Key)
        self.signed.append(("post", Key, ExpiresIn))
        # The policy is a base64 JSON document in the form, as on S3, and the
        # size ceiling is a condition inside it. That is where a test has to
        # read it from, because it is where a browser would be held to it.
        policy = base64.b64encode(json.dumps({
            "expiration": "2099-01-01T00:00:00Z",
            "conditions": [{"bucket": Bucket}, {"key": Key}, *(Conditions or [])],
        }).encode()).decode()
        return {"url": f"https://bucket.example/{Bucket}",
                "fields": {"key": Key, "policy": policy, "x-amz-signature": "stand-in",
                           **(Fields or {})}}

    @staticmethod
    def ceiling(post):
        """The content-length-range maximum in a presigned POST's policy, or None."""
        policy = json.loads(base64.b64decode(post["fields"]["policy"]))
        for condition in policy["conditions"]:
            if isinstance(condition, list) and condition[0] == "content-length-range":
                return condition[2]
        return None

    def upload(self, post, body, Bucket="proteincad-data"):
        """What the browser's POST to S3 does: refuse what the policy forbids, keep the rest."""
        body = body if isinstance(body, bytes) else str(body).encode()
        limit = self.ceiling(post)
        if limit is not None and len(body) > limit:
            raise Boom("EntityTooLarge: Your proposed upload exceeds the maximum allowed size")
        self.objects[(Bucket, post["fields"]["key"])] = body

    def list_objects_v2(self, Bucket, Prefix="", ContinuationToken=None, **_):
        self._allowed("get", Prefix)
        names = sorted(key for bucket, key in self.objects
                       if bucket == Bucket and key.startswith(Prefix))
        start = int(ContinuationToken or 0)
        page = names[start:start + self.page_size]
        more = start + self.page_size < len(names)
        out = {"Contents": [{"Key": key, "Size": len(self.objects[(Bucket, key)])}
                            for key in page], "IsTruncated": more}
        if more:
            out["NextContinuationToken"] = str(start + self.page_size)
        return out

    def delete_objects(self, Bucket, Delete, **_):
        for entry in Delete["Objects"]:
            self._allowed("delete", entry["Key"])
            self.objects.pop((Bucket, entry["Key"]), None)
        return {"Deleted": list(Delete["Objects"])}


class FakeSqs:
    """Enough SQS for several lanes.

    Keyed by queue url, because there is more than one queue now: work that
    needs a GPU and work that does not wait in different places, and a receipt
    handle is only valid against the queue that issued it. A fake that ignored
    the url would pass a worker that deletes messages from the wrong queue --
    which in the real thing does nothing at all, quietly, and hands the job
    out again when the visibility timeout lapses.

    `messages` is the default lane, so every test written when there was one
    queue still means the queue it meant. `default` is set by the harness;
    failing that, the first lane anything touches.
    """

    def __init__(self, default: str = ""):
        self.queues: dict = {}
        self.default = default
        self.deleted: list = []
        self.extended: list = []
        self.visible = 0
        self.fail = False

    def lane(self, url: str = "") -> list:
        """One queue's messages, created empty on first mention."""
        url = url or self.default
        if not self.default:
            self.default = url
        return self.queues.setdefault(url, [])

    @property
    def messages(self) -> list:
        return self.lane()

    def send_message(self, QueueUrl, MessageBody, **_):
        if self.fail:
            raise Boom("queue unavailable")
        lane = self.lane(QueueUrl)
        lane.append({"Body": MessageBody,
                     # Distinct per lane as well as per message, so a delete
                     # against the wrong queue is visible in `deleted`.
                     "ReceiptHandle": "r%d" % len(lane)})
        return {"MessageId": "m%d" % len(lane)}

    def receive_message(self, QueueUrl, **_):
        lane = self.lane(QueueUrl)
        return {"Messages": [lane.pop(0)]} if lane else {}

    def delete_message(self, QueueUrl, ReceiptHandle, **_):
        self.deleted.append(ReceiptHandle)

    def change_message_visibility(self, QueueUrl, ReceiptHandle, VisibilityTimeout, **_):
        self.extended.append((ReceiptHandle, VisibilityTimeout))

    # Exactly the attribute names SQS has, because a fake that answers to a
    # name the real service rejects is worse than no fake at all.
    #
    # There is no `ApproximateNumberOfMessagesVisible`. The depth of a queue is
    # `ApproximateNumberOfMessages`; `...NotVisible` and `...Delayed` are the
    # other two, and the symmetry of that set is presumably where the invented
    # name came from. This fake used to return the invented one, so the waker
    # and the worker both asked for it, 602 checks passed, and against the real
    # API every call failed with
    #
    #     InvalidAttributeName: Unknown Attribute
    #     ApproximateNumberOfMessagesVisible
    #
    # which cost the waker its entire purpose -- it has never once started a
    # machine for a queued job -- and cost the worker its idle shutdown, since
    # `time_to_stop` stays up when it cannot read the depth. Both failures are
    # silent by design: one logs and returns "nothing waiting", the other logs
    # and returns "do not stop".
    QUEUE_ATTRIBUTES = ("ApproximateNumberOfMessages",
                        "ApproximateNumberOfMessagesNotVisible",
                        "ApproximateNumberOfMessagesDelayed",
                        "QueueArn", "VisibilityTimeout", "All")

    def get_queue_attributes(self, QueueUrl, AttributeNames, **_):
        for name in AttributeNames:
            if name not in self.QUEUE_ATTRIBUTES:
                raise InvalidAttributeName(name)
        # `visible` stands in for messages in flight, and only on the default
        # lane: a worker that drains two queues sums them, and an override
        # applied to both would double whatever the test asked for.
        override = self.visible if (QueueUrl or self.default) == self.default else 0
        waiting = override if override else len(self.lane(QueueUrl))
        return {"Attributes": {"ApproximateNumberOfMessages": str(waiting),
                               "ApproximateNumberOfMessagesNotVisible": "0"}}


class InvalidAttributeName(Exception):
    """What SQS says when asked for an attribute that does not exist.

    Shaped like the real error, message included, because the message is what
    somebody will search for when it next happens:

        An error occurred (InvalidAttributeName) when calling the
        GetQueueAttributes operation: Unknown Attribute <name>.

    One invalid name rejects the whole call -- the valid names in the same
    request are not returned -- which is why the worker's two-name request
    failed as completely as the waker's one-name request.
    """

    def __init__(self, name):
        super().__init__(
            f"An error occurred (InvalidAttributeName) when calling the "
            f"GetQueueAttributes operation: Unknown Attribute {name}.")


class NotAuthorized(Exception):
    """What EC2 says when the policy's ec2:InstanceType condition does not match.

    Shaped like a botocore ClientError rather than like `Denied` above, which
    is S3's: the code differs, and the point of the fake is that the caller
    sees what AWS would actually send.
    """

    def __init__(self, message):
        super().__init__(message)
        self.response = {"Error": {"Code": "UnauthorizedOperation"}}


class NoCapacity(Exception):
    """What EC2 says when a zone has no room for the instance type you asked
    for. Not an error in the request; an error in the world."""

    def __init__(self, code="InsufficientInstanceCapacity"):
        super().__init__(f"{code}: We currently do not have sufficient capacity")
        self.response = {"Error": {"Code": code}}


class FakeEc2:
    """Enough EC2 to launch an instance that does not exist.

    `full` names the subnets that have no capacity, which is how the zone
    fallback is exercised -- and how "all three are full" is exercised, which
    is the case that has to fail cleanly rather than quietly launch something
    bigger.

    `over_quota` is the other refusal, and a different thing entirely: an
    account limit, the same in every zone, which no amount of retrying fixes.
    True means every type; a collection of instance types means those and not
    the rest, which is the real shape of it -- "Running On-Demand G and VT
    instances" and "Running On-Demand Standard instances" are different
    limits, and an account out of the first has plenty of the second.
    """

    def __init__(self, state="stopped", full=(), over_quota=False, allowed=None,
                 template_type="g4dn.xlarge"):
        self.state = state
        self.calls: list = []
        self.full = set(full)
        self.over_quota = over_quota
        self.launched: list = []
        self.next_id = 1
        # What the IAM policy would permit, when a test wants to prove that a
        # type the policy does not allow is refused rather than launched. None
        # means "do not model the policy", which is what most tests want.
        self.allowed = None if allowed is None else set(allowed)
        # What the launch template says, for a RunInstances that names no type.
        self.template_type = template_type

    def run_instances(self, LaunchTemplate=None, SubnetId=None, MinCount=1,
                      MaxCount=1, TagSpecifications=None, InstanceType=None,
                      **kwargs):
        self.calls.append(("run", SubnetId))
        kind = InstanceType or self.template_type
        if self.over_quota is True or (
                self.over_quota and kind in set(self.over_quota)):
            raise NoCapacity("VcpuLimitExceeded")
        # Before the capacity check, because IAM is evaluated before the
        # request reaches a zone: a type the policy refuses fails the same way
        # in an empty region as in a full one.
        if self.allowed is not None and kind not in self.allowed:
            raise NotAuthorized(
                f"not authorized to perform: ec2:RunInstances on resource: instance/* "
                f"because no identity-based policy allows it for {kind}")
        if SubnetId in self.full:
            raise NoCapacity()
        instance_id = "i-%012x" % self.next_id
        self.next_id += 1
        record = {
            "InstanceId": instance_id,
            "SubnetId": SubnetId,
            "LaunchTemplate": LaunchTemplate,
            # Echoed the way EC2 echoes it: the type that was actually
            # launched, which is the override when there is one and the
            # template's when there is not.
            "InstanceType": kind,
            "Placement": {"AvailabilityZone": (SubnetId or "subnet-x") + "z"},
            "Tags": [tag for spec in (TagSpecifications or []) for tag in spec["Tags"]],
            # Recorded so a test can prove what else a launch asked for when a
            # zone is full.
            "Overrides": {k: v for k, v in kwargs.items()},
        }
        self.launched.append(record)
        self.state = "pending"
        return {"Instances": [record]}

    def start_instances(self, InstanceIds, **_):
        self.calls.append(("start", tuple(InstanceIds)))
        self.state = "pending"
        return {}

    def stop_instances(self, InstanceIds, **_):
        self.calls.append(("stop", tuple(InstanceIds)))
        self.state = "stopping"
        return {}

    def terminate_instances(self, InstanceIds, **_):
        self.calls.append(("terminate", tuple(InstanceIds)))
        self.state = "shutting-down"
        return {}

    def describe_instances(self, InstanceIds=None, **_):
        self.calls.append(("describe", tuple(InstanceIds or ())))
        wanted = (InstanceIds or ["i-test"])[0]
        launched = next((one for one in self.launched
                         if one["InstanceId"] == wanted), None)
        return {"Reservations": [{"Instances": [{
            "InstanceId": wanted,
            "State": {"Name": self.state},
            "InstanceType": (launched or {}).get("InstanceType", self.template_type),
            "PublicIpAddress": "203.0.113.7",
            "PrivateIpAddress": "10.0.0.7",
        }]}]}
