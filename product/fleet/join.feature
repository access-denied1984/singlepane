Feature: A machine joins the hub
  A hub hands work to runners. The owner makes a join code on the hub and gives it to a machine once.

  Rule: A join code lets one machine join

    Scenario: A machine joins the hub with a one-time code
      Given the hub has a join code
      When a machine named beta joins with the code
      Then the hub gives beta its token
      And the hub lists the machines alpha and beta
      And the code does not let another machine join
