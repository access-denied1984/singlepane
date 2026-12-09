Feature: A task the owner stopped
  A stop is the owner's decision: the engine does not take it back.

  Rule: A label alone does not restart a stopped task

    Scenario: A stopped task stays stopped while the tracker shows Status current
      Given task 1 is in work
      And the owner stops task 1
      And the tracker shows task 1 with Status: current
      When the engine takes one more step of task 1
      Then the step adds nothing to the journal of task 1
      And no agent was started for task 1
      And task 1 shows as ended: stopped by the owner
