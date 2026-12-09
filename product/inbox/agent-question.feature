Feature: An agent's question
  A role that needs the owner asks with its own options; the inbox shows them as the role wrote them.

  Rule: The question shows the role's own options, the recommended one marked

    Scenario: The options of the role are shown with the recommended one marked
      Given the worker of task 1 asks "who?" with the options "Retry it by hand" and "Another way", recommending the first
      When the owner opens the inbox
      Then the inbox holds the question "who?" of task 1
      And its options are "Retry it by hand" and "Another way"
      And "Retry it by hand" is marked as recommended
      And "Another way" is not marked as recommended

  Rule: An answer reaches the role

    Scenario: The chosen option is journalled for the role
      Given the worker of task 1 asks "who?" with the options "Retry it by hand" and "Another way", recommending the first
      When the owner chooses "Another way"
      Then the journal of task 1 ends with the answer option "other"
      And the inbox no longer holds the question
